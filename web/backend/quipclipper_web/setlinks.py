"""Action targets that cross hosted sets (M28).

A LeadStinger set file names an action's targets by place: ``{"set": 1, "tile": 3}`` is the
fourth tile of the file's second set, and no ``tile`` is every tile of it. A hosted set
stands alone, so a target in another set is kept as a *link* instead::

    {"set": 1, "hosted_set": "<that set's id>", "hosted_tile": "<that tile's hosted_id>"}

``set`` is any place but 0 (this set): a reader that doesn't know links finds no such set in
the file and passes the target over. The tile a link names carries ``hosted_id``, a field
like any other, so it goes with the tile when tiles are moved, edited or removed. A link
with no ``hosted_tile`` is every tile of the set. A link whose set or tile is gone stays and
is reported as such (:func:`describe`).

Pure functions over manifests: no files, no requests.
"""

from __future__ import annotations

import re
import secrets
from typing import Iterable, Iterator

SET, TILE, ID = "hosted_set", "hosted_tile", "hosted_id"
ELSEWHERE = 1       # the ``set`` a link carries in a one-set manifest

_SET_ID = re.compile(r"[0-9a-f]{16}")


def _tiles(the_set: dict) -> list:
    tiles = the_set.get("tiles")
    return tiles if isinstance(tiles, list) else []


def _target_lists(the_set: dict) -> Iterator[tuple[dict, list]]:
    """(action, its targets) of every action tile."""
    for tile in _tiles(the_set):
        action = tile.get("action") if isinstance(tile, dict) else None
        if isinstance(action, dict) and isinstance(action.get("targets"), list):
            yield action, action["targets"]


def _place(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def link(target) -> tuple[str, str | None] | None:
    """The (set id, tile id or None for the whole set) a target links to; None when it
    isn't a link."""
    if not isinstance(target, dict) or target.get("set", 0) == 0:
        return None
    sid = target.get(SET)
    if not isinstance(sid, str) or not _SET_ID.fullmatch(sid):
        return None
    return sid, str(target[TILE]) if target.get(TILE) is not None else None


def links(the_set: dict) -> list[tuple[str, str | None]]:
    """Every link of a set's actions, each once, in the order they come."""
    found = (link(t) for _action, targets in _target_lists(the_set) for t in targets)
    return list(dict.fromkeys(x for x in found if x))


def linked_sets(the_set: dict) -> list[str]:
    """The ids of the sets a set's actions reach into, each once."""
    return list(dict.fromkeys(sid for sid, _tile in links(the_set)))


def _find(the_set: dict, tile_id: str) -> int | None:
    return next((i for i, t in enumerate(_tiles(the_set))
                 if isinstance(t, dict) and t.get(ID) == tile_id), None)


def describe(the_set: dict, others: dict[str, dict]) -> list[dict]:
    """What each link of the set is now. ``others``: the linked sets that exist, by id."""
    out = []
    for sid, tile_id in links(the_set):
        other = others.get(sid)
        at = _find(other, tile_id) if other is not None and tile_id is not None else None
        state = ("set_gone" if other is None else
                 "tile_gone" if tile_id is not None and at is None else "ok")
        out.append({SET: sid, TILE: tile_id, "state": state,
                    "set_name": other.get("name", "") if other is not None else None,
                    "tile": at,
                    "title": _tiles(other)[at].get("title") if at is not None else None})
    return out


def from_places(sets: list[dict], ids: list[str]) -> list[int]:
    """Turn the targets of one file's sets, just split into hosted sets with ``ids``, from
    places in the file into places in their own set and links. Changes ``sets``; returns
    how many targets of each set were dropped because they name nothing in the file."""
    dropped = []
    for index, the_set in enumerate(sets):
        lost = 0
        for action, targets in _target_lists(the_set):
            kept = []
            for t in targets:
                moved = _from_place(t, index, sets, ids)
                if moved is None:
                    lost += 1
                else:
                    kept.append(moved)
            action["targets"] = kept
        dropped.append(lost)
    return dropped


def _from_place(target, index: int, sets: list[dict], ids: list[str]) -> dict | None:
    if not isinstance(target, dict):
        return None
    at = target.get("set", 0)
    if not _place(at):
        return None
    if at >= len(sets):  # not in the file: a link from an earlier download, or nothing
        return {**target, "set": ELSEWHERE} if link(target) else None
    plain = {k: v for k, v in target.items() if k not in (SET, TILE)}
    if at == index:
        return {**plain, "set": 0}
    out = {**plain, "set": ELSEWHERE, SET: ids[at]}
    tile = out.pop("tile", None)
    if tile is not None:
        tiles = _tiles(sets[at])
        if not _place(tile) or tile >= len(tiles) or not isinstance(tiles[tile], dict):
            return None
        out[TILE] = _tile_id(tiles, tile)
    return out


def _tile_id(tiles: list, at: int) -> str:
    """The tile's ``hosted_id``, given one if it has none of its own."""
    own = tiles[at].get(ID)
    if not isinstance(own, str) or not own or any(
            isinstance(t, dict) and t.get(ID) == own for t in tiles[:at]):
        own = tiles[at][ID] = secrets.token_hex(6)
    return own


def to_places(sets: list[dict], ids: list[str]) -> None:
    """The reverse, for a file holding the hosted sets ``ids``: links into them become
    places in the file; the others stay links, with a ``set`` the file doesn't have.
    Changes ``sets``."""
    outside = len(sets)
    for index, the_set in enumerate(sets):
        for action, targets in _target_lists(the_set):
            action["targets"] = [_to_place(t, index, outside, sets, ids) for t in targets]


def _to_place(target, index: int, outside: int, sets: list[dict], ids: list[str]):
    if not isinstance(target, dict):
        return target
    if target.get("set", 0) == 0:
        return {**target, "set": index}
    to = link(target)
    if to is not None and to[0] in ids:
        at = ids.index(to[0])
        tile = _find(sets[at], to[1]) if to[1] is not None else None
        if to[1] is None or tile is not None:
            plain = {k: v for k, v in target.items() if k not in (SET, TILE, "tile")}
            return {**plain, "set": at, **({} if tile is None else {"tile": tile})}
    return {**target, "set": outside}


def carry_ids(old: dict, new: dict) -> None:
    """Give ``new``, about to replace ``old``, the tile ids it came without. LeadStinger
    drops fields it doesn't know, so a set it pushes back has lost them. Tiles are matched
    as LeadStinger matches a pulled set to its own (the same clip and title), then by a clip
    only one tile on each side has; one that could be either of two is left without."""
    old_left = [t for t in _tiles(old) if isinstance(t, dict)]
    new_left = [t for t in _tiles(new) if isinstance(t, dict)]
    have = {t[ID] for t in new_left if isinstance(t.get(ID), str)}
    if all(t.get(ID) is None or t[ID] in have for t in old_left):
        return
    old_left = [t for t in old_left if t.get(ID) is None or t[ID] not in have]
    new_left = [t for t in new_left if t.get(ID) is None]

    def clip(tile: dict) -> str:
        return str(tile.get("file") or "").split(".", 1)[0]  # media/<sha256>

    def pair(key, only_one: bool, was: list[dict], now: list[dict]) -> tuple[list, list]:
        a, b = _groups(was, key), _groups(now, key)
        done: set[int] = set()
        for k, olds in a.items():
            news = b.get(k, [])
            if k is None or len(olds) > len(news) or only_one and len(news) != 1:
                continue
            for o, n in zip(olds, news):
                if o.get(ID) is not None:
                    n[ID] = o[ID]
                done.update((id(o), id(n)))
        return [t for t in was if id(t) not in done], [t for t in now if id(t) not in done]

    old_left, new_left = pair(lambda t: (clip(t), str(t.get("title") or "")), False,
                              old_left, new_left)
    pair(lambda t: clip(t) or None, True, old_left, new_left)


def _groups(tiles: Iterable[dict], key) -> dict:
    out: dict = {}
    for t in tiles:
        out.setdefault(key(t), []).append(t)
    return out
