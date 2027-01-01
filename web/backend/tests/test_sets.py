"""Hosted LeadStinger sets (M28): the store, its API, its scopes and its limits."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quipclipper import setedit
from quipclipper_web import sets as sets_mod
from quipclipper_web.app import create_app
from quipclipper_web.config import Settings

CSRF = {"X-Quipclipper": "1"}


def _client(tmp_path: Path, **env: str) -> TestClient:
    clips = tmp_path / "clips"
    clips.mkdir(parents=True, exist_ok=True)
    base = {"QC_STATE_DIR": str(tmp_path / "state"), "QC_CLIPS_DIR": str(clips)}
    return TestClient(create_app(Settings.from_env({**base, **env})), client=("127.0.0.1", 5))


def flac(tag: str, size: int = 64) -> bytes:
    return b"fLaC" + (tag.encode() * size)[:size]


PNG = b"\x89PNG\r\n\x1a\n" + b"picture" * 4


def lsset(manifest: dict, files: dict[str, bytes], *, prefix: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(prefix + "manifest.json", json.dumps(manifest))
        for name, data in files.items():
            zf.writestr(prefix + name, data)
    return buf.getvalue()


def v3(*sets: dict, **top) -> dict:
    return {"format": "leadstinger-set", "version": 3, "app": "LeadStinger 0.9",
            **top, "sets": list(sets)}


BRIDGE = {"name": "Bridge", "columns": 4, "rows": [2], "blanks": [[0, 3]],
          "future_set_field": {"keep": [1, 2]},
          "tiles": [
              {"file": "Bridge/01 Red Alert.flac", "title": "Red Alert", "hotkey": "q",
               "color": "red", "trim_start": 0.5, "cues": [{"start": 0, "end": 1, "text": "x"}],
               "picture": "Bridge/pictures/01 Red Alert.png", "picture_fit": "fit",
               "some_new_tile_field": {"nested": True}},
              {"file": "Bridge/02 Engage.flac", "title": "Engage", "volume": 0.8},
          ]}
BRIDGE_FILES = {"Bridge/01 Red Alert.flac": flac("red"), "Bridge/02 Engage.flac": flac("eng"),
                "Bridge/pictures/01 Red Alert.png": PNG}


def upload(c: TestClient, data: bytes, **query):
    return c.post("/api/sets", content=data, params=query, headers=CSRF)


def one(c: TestClient, data: bytes = None) -> dict:
    r = upload(c, data or lsset(v3(BRIDGE), BRIDGE_FILES))
    assert r.status_code == 200, r.text
    return r.json()["sets"][0]


# --- upload, list, get ----------------------------------------------------------------------


def test_an_uploaded_set_is_kept_unpacked_with_every_field_and_media_by_hash(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    assert (s["name"], s["revision"], s["tiles"], s["format"], s["version"]) == (
        "Bridge", 1, 2, "leadstinger-set", 3)
    got = c.get(f"/api/sets/{s['id']}").json()
    m = got["manifest"]
    assert m["app"] == "LeadStinger 0.9" and len(m["sets"]) == 1
    the_set = m["sets"][0]
    assert the_set["future_set_field"] == {"keep": [1, 2]}
    assert (the_set["rows"], the_set["blanks"]) == ([2], [[0, 3]])
    red = the_set["tiles"][0]
    assert red["some_new_tile_field"] == {"nested": True}
    assert (red["hotkey"], red["color"], red["cues"]) == ("q", "red", BRIDGE["tiles"][0]["cues"])
    sha = hashlib.sha256(flac("red")).hexdigest()
    assert red["file"] == f"media/{sha}.flac"
    assert red["picture"] == f"media/{hashlib.sha256(PNG).hexdigest()}.png"
    assert {x["name"] for x in got["media"]} == {red["file"][6:], red["picture"][6:],
                                                  the_set["tiles"][1]["file"][6:]}
    # The folder is itself a LeadStinger pack: manifest.json + the files it names.
    folder = tmp_path / "state" / "sets" / s["id"]
    assert json.loads((folder / "manifest.json").read_text()) == m
    assert (folder / red["file"]).read_bytes() == flac("red")


def test_the_list_has_an_etag_that_changes_with_any_set(tmp_path):
    c = _client(tmp_path)
    assert c.get("/api/sets").json()["sets"] == []
    s = one(c)
    r = c.get("/api/sets")
    tag = r.headers["etag"]
    assert r.json()["etag"] == tag and [x["id"] for x in r.json()["sets"]] == [s["id"]]
    assert c.get("/api/sets", headers={"If-None-Match": tag}).status_code == 304
    assert c.get("/api/sets", headers={"If-None-Match": "W/" + tag}).status_code == 304
    c.post(f"/api/sets/{s['id']}/rename", json={"name": "Bridge Crew"}, headers=CSRF)
    assert c.get("/api/sets", headers={"If-None-Match": tag}).status_code == 200


def test_one_set_has_an_etag_of_its_revision(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    r = c.get(f"/api/sets/{s['id']}")
    assert r.headers["etag"] == f'"{s["id"]}-1"'
    assert c.get(f"/api/sets/{s['id']}", headers={"If-None-Match": r.headers["etag"]}
                 ).status_code == 304


CUES = {"name": "Cues", "tiles": [
    {"file": "", "title": "Stop all", "action": {"kind": "stop", "fade": 1, "targets": [
        {"set": 1, "tile": 1}, {"set": 0, "tile": 1, "offset": 0.5}, {"set": 1},
        {"set": 0}]}},
    {"file": "Cues/a.flac", "title": "A"}]}


def two_sets(c: TestClient) -> tuple[str, str]:
    """Bridge and Cues from one file; "Stop all" in Cues acts on both. Their ids."""
    r = upload(c, lsset(v3(BRIDGE, CUES), {**BRIDGE_FILES, "Cues/a.flac": flac("a")}))
    assert r.status_code == 200, r.text
    assert r.json()["warnings"] == []
    assert [s["name"] for s in r.json()["sets"]] == ["Bridge", "Cues"]
    return tuple(s["id"] for s in r.json()["sets"])


def read(c: TestClient, sid: str) -> dict:
    return c.get(f"/api/sets/{sid}").json()


def put(c: TestClient, sid: str, manifest: dict) -> dict:
    r = c.put(f"/api/sets/{sid}/manifest", json=manifest, headers=CSRF,
              params={"base_revision": read(c, sid)["revision"]})
    assert r.status_code == 200, r.text
    return r.json()


def link_states(c: TestClient, sid: str) -> list[tuple]:
    return [(x["state"], x["set_name"], x["tile"], x["title"]) for x in read(c, sid)["links"]]


def download(c: TestClient, sid: str, **query) -> tuple[bytes, dict]:
    r = c.get(f"/api/sets/{sid}/lsset", params=query)
    assert r.status_code == 200, r.text
    return r.content, json.loads(zipfile.ZipFile(io.BytesIO(r.content)).read("manifest.json"))


def targets(manifest: dict, at: int = 0) -> list:
    return manifest["sets"][at]["tiles"][0]["action"]["targets"]


def test_a_multi_set_file_makes_one_set_each_and_links_targets_across_them(tmp_path):
    c = _client(tmp_path)
    bridge, cues = two_sets(c)
    engage = read(c, bridge)["manifest"]["sets"][0]["tiles"][1]["hosted_id"]
    got = read(c, cues)
    assert targets(got["manifest"]) == [
        {"set": 0, "tile": 1},
        {"set": 1, "offset": 0.5, "hosted_set": bridge, "hosted_tile": engage},
        {"set": 0}, {"set": 1, "hosted_set": bridge}]
    assert got["manifest"]["sets"][0]["tiles"][0]["file"] == ""
    assert got["linked_sets"] == [bridge] and read(c, bridge)["linked_sets"] == []
    assert link_states(c, cues) == [("ok", "Bridge", 1, "Engage"), ("ok", "Bridge", None, None)]
    # Only a tile something points at gets an id.
    assert "hosted_id" not in read(c, bridge)["manifest"]["sets"][0]["tiles"][0]


def test_linked_sets_download_as_one_file_with_their_actions_intact(tmp_path):
    c = _client(tmp_path)
    bridge, cues = two_sets(c)
    data, m = download(c, cues, linked=True)
    assert [s["name"] for s in m["sets"]] == ["Cues", "Bridge"]
    assert targets(m) == [{"set": 0, "tile": 1}, {"set": 1, "tile": 1, "offset": 0.5},
                          {"set": 0}, {"set": 1}]
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert {"Cues/02 A.flac", "Bridge/02 Engage.flac"} <= set(names)
    # Uploaded again, the copies link to each other, not to the first ones.
    again = upload(c, data).json()
    assert again["warnings"] == []
    cues2, bridge2 = (s["id"] for s in again["sets"])
    assert read(c, cues2)["linked_sets"] == [bridge2]
    assert link_states(c, cues2)[0] == ("ok", "Bridge 2", 1, "Engage")
    # Bridge reaches into no other set: alone either way.
    assert len(download(c, bridge, linked=True)[1]["sets"]) == 1


def test_links_both_ways_and_through_a_third_set_all_come_along(tmp_path):
    c = _client(tmp_path)

    def acts(name, *to):
        return {"name": name, "tiles": [{"file": "", "title": name, "action": {
            "kind": "stop", "targets": list(to)}}]}
    made = upload(c, lsset(v3(acts("A", {"set": 1, "tile": 0}), acts("B", {"set": 2}),
                              acts("C", {"set": 0, "tile": 0}, {"set": 2, "tile": 0})),
                           {})).json()["sets"]
    _data, m = download(c, made[1]["id"], linked=True)
    assert [s["name"] for s in m["sets"]] == ["B", "C", "A"]
    assert [targets(m, i) for i in range(3)] == [
        [{"set": 1}], [{"set": 2, "tile": 0}, {"set": 1, "tile": 0}], [{"set": 0, "tile": 0}]]


def test_a_set_downloaded_alone_names_no_wrong_set_and_uploads_back_linked(tmp_path):
    c = _client(tmp_path)
    bridge, cues = two_sets(c)
    data, m = download(c, cues)
    assert len(m["sets"]) == 1
    # LeadStinger reads `set` as a place in the file: 1 is past its one set.
    assert [t["set"] for t in targets(m)] == [0, 1, 0, 1]
    r = c.put(f"/api/sets/{cues}", content=data, params={"base_revision": 1}, headers=CSRF)
    assert r.json()["warnings"] == []
    assert link_states(c, cues)[0] == ("ok", "Bridge", 1, "Engage")


def test_a_link_follows_its_pad_through_the_editors_changes(tmp_path):
    c = _client(tmp_path)
    bridge, cues = two_sets(c)
    tag = c.get(f"/api/sets/{cues}").headers["etag"]
    m = read(c, bridge)["manifest"]
    for op in ({"op": "move", "tile": 1, "to": {"kind": "row", "row": 0}},
               {"op": "set", "tile": 0, "field": "title", "value": "Make it so"}):
        m = setedit.apply(m, op)
    put(c, bridge, m)
    assert link_states(c, cues)[0] == ("ok", "Bridge", 0, "Make it so")
    assert targets(download(c, cues, linked=True)[1])[1] == {"set": 1, "tile": 0, "offset": 0.5}
    # Cues itself didn't change, but what it links to did.
    r = c.get(f"/api/sets/{cues}", headers={"If-None-Match": tag})
    assert (r.status_code, r.json()["revision"]) == (200, 1)
    # Its own pads moved: the link stays as it was.
    before = targets(read(c, cues)["manifest"])[1]
    m = setedit.apply(read(c, cues)["manifest"],
                      {"op": "move", "tile": 1, "to": {"kind": "row", "row": 0}})
    put(c, cues, m)
    moved = read(c, cues)["manifest"]["sets"][0]["tiles"][1]["action"]["targets"]
    assert moved[0] == {"set": 0, "tile": 0} and moved[1] == before


def test_a_link_to_a_removed_pad_or_a_deleted_set_stays_and_says_so(tmp_path):
    c = _client(tmp_path)
    bridge, cues = two_sets(c)
    put(c, bridge, setedit.apply(read(c, bridge)["manifest"], {"op": "remove", "tile": 1}))
    assert link_states(c, cues)[0] == ("tile_gone", "Bridge", None, None)
    # In the file it names no set, never another pad.
    left = targets(download(c, cues, linked=True)[1])
    assert (left[1]["set"], left[1]["hosted_set"], left[3]) == (2, bridge, {"set": 1})
    c.delete(f"/api/sets/{bridge}", headers=CSRF)
    assert {x[0] for x in link_states(c, cues)} == {"set_gone"}
    assert read(c, cues)["revision"] == 1
    data, m = download(c, cues, linked=True)
    assert len(m["sets"]) == 1 and [t["set"] for t in targets(m)] == [0, 1, 0, 1]
    r = upload(c, data).json()
    assert len(r["warnings"]) == 1 and "doesn't have" in r["warnings"][0]


def without_ids(manifest: dict) -> dict:
    """The manifest as LeadStinger pushes it: fields it doesn't know are gone."""
    m = json.loads(json.dumps(manifest))
    for tile in m["sets"][0]["tiles"]:
        tile.pop("hosted_id", None)
    return m


def test_a_push_that_lost_the_ids_gets_them_back_by_clip_and_title(tmp_path):
    c = _client(tmp_path)
    bridge, cues = two_sets(c)
    m = without_ids(read(c, bridge)["manifest"])
    m["sets"][0]["tiles"].reverse()
    put(c, bridge, m)
    assert link_states(c, cues)[0] == ("ok", "Bridge", 0, "Engage")
    m["sets"][0]["tiles"][0]["title"] = "Go"   # a new title, but the only pad with its clip
    put(c, bridge, m)
    assert link_states(c, cues)[0] == ("ok", "Bridge", 0, "Go")
    # The same through a whole set file.
    file = lsset(v3({"name": "Bridge", "tiles": [{"file": "x.flac", "title": "New"},
                                                 {"file": "y.flac", "title": "Go"}]}),
                 {"x.flac": flac("new"), "y.flac": flac("eng")})
    r = c.put(f"/api/sets/{bridge}", content=file, params={"base_revision": 3}, headers=CSRF)
    assert r.status_code == 200
    assert link_states(c, cues)[0] == ("ok", "Bridge", 1, "Go")


def test_an_id_is_never_given_to_a_pad_that_may_be_another(tmp_path):
    c = _client(tmp_path)
    twins = {"name": "Twins", "tiles": [{"file": "a.flac", "title": "A"},
                                        {"file": "a.flac", "title": "A"}]}
    act = {"name": "Act", "tiles": [{"file": "", "title": "Stop", "action": {
        "kind": "stop", "targets": [{"set": 0, "tile": 0}]}}]}
    twin, acts = (s["id"] for s in upload(c, lsset(v3(twins, act), {"a.flac": flac("a")})
                                          ).json()["sets"])
    # The pad it is on is removed; the other one, the same clip and title, isn't it.
    put(c, twin, setedit.apply(read(c, twin)["manifest"], {"op": "remove", "tile": 0}))
    assert link_states(c, acts) == [("tile_gone", "Twins", None, None)]


def test_replacing_a_set_without_its_links_says_so(tmp_path):
    c = _client(tmp_path)
    _bridge, cues = two_sets(c)
    plain = {"name": "Cues", "tiles": [{"file": "a.flac", "title": "A"}]}
    r = c.put(f"/api/sets/{cues}", content=lsset(v3(plain), {"a.flac": flac("a")}),
              params={"base_revision": 1}, headers=CSRF)
    assert len(r.json()["warnings"]) == 1 and "other hosted sets" in r.json()["warnings"][0]


def test_a_pad_is_given_an_id_to_link_to_without_a_new_revision(tmp_path):
    c = _client(tmp_path)
    bridge, cues = two_sets(c)
    before, tag = read(c, bridge), c.get(f"/api/sets/{bridge}").headers["etag"]

    def give(tile, **query):
        return c.post(f"/api/sets/{bridge}/tiles/{tile}/id", params=query, headers=CSRF)
    given = give(0, base_revision=1).json()
    assert (given["id"], given["tile"], given["revision"]) == (bridge, 0, 1)
    # A browser that kept its copy is given the new one.
    r = c.get(f"/api/sets/{bridge}", headers={"If-None-Match": tag})
    assert r.status_code == 200 and r.headers["etag"] != tag
    now = read(c, bridge)
    assert (now["revision"], now["updated"]) == (1, before["updated"])
    want = json.loads(json.dumps(before["manifest"]))
    want["sets"][0]["tiles"][0]["hosted_id"] = given["hosted_id"]
    assert now["manifest"] == want, "only the id is new"
    assert give(0).json() == given                                     # asked again: the same
    assert give(1).json()["hosted_id"] == want["sets"][0]["tiles"][1]["hosted_id"]
    assert give(9).status_code == 404 and give(0, base_revision=2).status_code == 409
    # An action in Cues links to it with the editor's own operation.
    put(c, cues, setedit.apply(read(c, cues)["manifest"], {
        "op": "target", "tile": 0, "do": "add",
        "to": {"hosted_set": bridge, "hosted_tile": given["hosted_id"]}}))
    assert link_states(c, cues)[-1] == ("ok", "Bridge", 0, "Red Alert")
    assert targets(download(c, cues, linked=True)[1])[-1] == {"set": 1, "tile": 0}
    # An editor that read Bridge before the id was given saves it: the id is put back.
    r = c.put(f"/api/sets/{bridge}/manifest", json=before["manifest"],
              params={"base_revision": 1}, headers=CSRF)
    assert r.json()["revision"] == 2
    assert link_states(c, cues)[-1] == ("ok", "Bridge", 0, "Red Alert")


def test_a_copy_reaches_into_the_same_sets(tmp_path):
    c = _client(tmp_path)
    bridge, cues = two_sets(c)
    copy = c.post(f"/api/sets/{cues}/duplicate", json={}, headers=CSRF).json()
    assert copy["linked_sets"] == [bridge]
    c.post(f"/api/sets/{bridge}/duplicate", json={}, headers=CSRF)
    assert read(c, cues)["linked_sets"] == [bridge]


def test_targets_that_name_nothing_are_dropped_with_a_warning(tmp_path):
    c = _client(tmp_path)
    odd = {"name": "Odd", "tiles": [{"file": "", "title": "Stop", "action": {
        "kind": "stop", "targets": [{"set": 7}, {"set": 1, "tile": 9}, {"set": -1}, "x",
                                    {"set": True}, {"set": 1, "tile": "0"}, {"tile": 0}]}}]}
    r = upload(c, lsset(v3(odd, {"name": "B", "tiles": []}), {})).json()
    assert len(r["warnings"]) == 1 and "6 action target" in r["warnings"][0]
    assert targets(read(c, r["sets"][0]["id"])["manifest"]) == [{"tile": 0, "set": 0}]


def test_the_linked_file_has_the_oldest_version_of_its_sets(tmp_path):
    """Before version 3 every hotkey was written; LeadStinger tells by the file's version."""
    c = _client(tmp_path)
    bridge, cues = two_sets(c)
    put(c, bridge, {**read(c, bridge)["manifest"], "version": 2})
    assert download(c, cues, linked=True)[1]["version"] == 2
    assert download(c, cues)[1]["version"] == 3


def test_a_zipped_pack_folder_and_a_starter_manifest_are_set_files_too(tmp_path):
    c = _client(tmp_path)
    starter = {"format": "leadstinger-starter", "version": 1, "theme": "panel",
               "sets": [{"name": "Reactions", "tiles": [{"file": "Reactions/x.flac"}]}]}
    r = upload(c, lsset(starter, {"Reactions/x.flac": flac("x")}, prefix="Starter/"))
    assert r.status_code == 200, r.text
    m = c.get(f"/api/sets/{r.json()['sets'][0]['id']}").json()["manifest"]
    assert (m["format"], m["version"], m["theme"]) == ("leadstinger-set", 3, "panel")


def test_an_older_set_file_keeps_its_version(tmp_path):
    # LeadStinger reads a version-2 file's hotkeys differently (they were all written).
    c = _client(tmp_path)
    r = upload(c, lsset({**v3(BRIDGE), "version": 2}, BRIDGE_FILES))
    assert r.json()["sets"][0]["version"] == 2


def test_names_are_numbered_and_name_names_a_one_set_upload(tmp_path):
    c = _client(tmp_path)
    one(c)
    assert one(c)["name"] == "Bridge 2"
    r = upload(c, lsset(v3(BRIDGE), BRIDGE_FILES), name="Engineering")
    assert r.json()["sets"][0]["name"] == "Engineering"
    two = lsset(v3(BRIDGE, {**BRIDGE, "name": "Other"}), BRIDGE_FILES)
    assert upload(c, two, name="X").status_code == 422


# --- media and download ---------------------------------------------------------------------


def test_media_by_hash_is_cacheable_and_answers_ranges(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    name = c.get(f"/api/sets/{s['id']}").json()["manifest"]["sets"][0]["tiles"][0]["file"][6:]
    sha = name.split(".")[0]
    r = c.get(f"/api/sets/{s['id']}/media/{name}")
    assert r.status_code == 200 and r.content == flac("red")
    assert r.headers["content-type"] == "audio/flac"
    assert "immutable" in r.headers["cache-control"] and r.headers["etag"] == f'"{sha}"'
    r = c.get(f"/api/sets/{s['id']}/media/{sha}", headers={"Range": "bytes=0-3"})
    assert r.status_code == 206 and r.content == b"fLaC"
    assert c.get(f"/api/sets/{s['id']}/media/{'0' * 64}.flac").status_code == 404
    assert c.get(f"/api/sets/{s['id']}/media/..%2Fset.json").status_code == 404
    assert c.get("/api/sets/nope/media/x").status_code == 404


def test_a_download_is_a_set_file_with_named_clips_that_uploads_back_the_same(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    r = c.get(f"/api/sets/{s['id']}/lsset")
    assert r.status_code == 200 and "Bridge.lsset" in r.headers["content-disposition"]
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    names = set(zf.namelist())
    assert {"manifest.json", "Bridge/01 Red Alert.flac", "Bridge/02 Engage.flac",
            "Bridge/pictures/01 Red Alert.png"} == names
    m = json.loads(zf.read("manifest.json"))
    assert m["sets"][0]["tiles"][0]["file"] == "Bridge/01 Red Alert.flac"
    assert zf.read("Bridge/01 Red Alert.flac") == flac("red")
    again = one(c, r.content)
    a = c.get(f"/api/sets/{s['id']}").json()["manifest"]
    b = c.get(f"/api/sets/{again['id']}").json()["manifest"]
    b["sets"][0]["name"] = a["sets"][0]["name"]
    assert a == b
    assert not list((tmp_path / "state" / "sets" / ".tmp").glob("export-*"))


def test_a_theme_travels_with_the_set(tmp_path):
    c = _client(tmp_path)
    data = lsset(v3(BRIDGE, theme="console", theme_file="neon.lstheme"),
                 {**BRIDGE_FILES, "neon.lstheme/theme.json": b'{"name": "Neon"}'})
    s = one(c, data)
    m = c.get(f"/api/sets/{s['id']}").json()["manifest"]
    assert m["theme_file"] == "theme/neon.lstheme"
    zf = zipfile.ZipFile(io.BytesIO(c.get(f"/api/sets/{s['id']}/lsset").content))
    assert json.loads(zf.read("manifest.json"))["theme_file"] == "neon.lstheme"
    assert zf.read("neon.lstheme/theme.json") == b'{"name": "Neon"}'


# --- revisions -----------------------------------------------------------------------------


def test_replacing_needs_the_current_revision_and_a_stale_one_is_409(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    newer = lsset(v3({**BRIDGE, "tiles": BRIDGE["tiles"][1:]}), BRIDGE_FILES)
    r = c.put(f"/api/sets/{s['id']}", content=newer, params={"base_revision": 1},
              headers=CSRF)
    assert r.status_code == 200, r.text
    assert (r.json()["sets"][0]["revision"], r.json()["sets"][0]["tiles"]) == (2, 1)
    assert r.json()["sets"][0]["id"] == s["id"]
    r = c.put(f"/api/sets/{s['id']}", content=newer, params={"base_revision": 1},
              headers=CSRF)
    assert r.status_code == 409 and r.json()["revision"] == 2
    assert "revision 2" in r.json()["detail"]
    assert c.put(f"/api/sets/{s['id']}", content=newer, headers=CSRF).status_code == 422
    # The old clips the new set doesn't use are gone with it.
    assert len(c.get(f"/api/sets/{s['id']}").json()["media"]) == 1


def test_a_manifest_edit_keeps_unknown_fields_and_prunes_media_it_drops(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    m = c.get(f"/api/sets/{s['id']}").json()["manifest"]
    m["sets"][0]["tiles"].pop(1)
    m["sets"][0]["tiles"][0]["brand_new"] = [1, {"a": None}]
    m["sets"][0]["name"] = "Bridge (edited)"
    r = c.put(f"/api/sets/{s['id']}/manifest", content=json.dumps(m),
              params={"base_revision": 1}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert (r.json()["revision"], r.json()["name"]) == (2, "Bridge (edited)")
    got = c.get(f"/api/sets/{s['id']}").json()
    assert got["manifest"] == m
    assert len(got["media"]) == 2  # the clip and the picture of the tile left
    stale = c.put(f"/api/sets/{s['id']}/manifest", content=json.dumps(m),
                  params={"base_revision": 1}, headers=CSRF)
    assert stale.status_code == 409 and stale.json()["revision"] == 2


@pytest.mark.parametrize("change,needle", [
    (lambda m: m["sets"].append(dict(m["sets"][0])), "exactly one set"),
    (lambda m: m["sets"][0]["tiles"][0].update(file="../../etc/passwd"), "media/"),
    (lambda m: m["sets"][0]["tiles"][0].update(file="media/" + "a" * 64 + ".flac"),
     "upload it first"),
    (lambda m: m.update(format="something-else"), "format"),
    (lambda m: m.update(theme_file="../x"), "theme_file"),
    (lambda m: m["sets"][0].update(name=""), "name"),
])
def test_a_bad_manifest_is_refused_and_changes_nothing(tmp_path, change, needle):
    c = _client(tmp_path)
    s = one(c)
    m = c.get(f"/api/sets/{s['id']}").json()["manifest"]
    change(m)
    r = c.put(f"/api/sets/{s['id']}/manifest", content=json.dumps(m),
              params={"base_revision": 1}, headers=CSRF)
    assert r.status_code == 422 and needle in r.json()["detail"], r.text
    assert c.get(f"/api/sets/{s['id']}").json()["revision"] == 1


def test_new_media_then_a_manifest_naming_it(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    r = c.post(f"/api/sets/{s['id']}/media", content=flac("new"), headers=CSRF)
    assert r.status_code == 200
    added = r.json()
    assert added["file"] == f"media/{hashlib.sha256(flac('new')).hexdigest()}.flac"
    assert c.get(f"/api/sets/{s['id']}").json()["revision"] == 1  # not changed by it
    m = c.get(f"/api/sets/{s['id']}").json()["manifest"]
    m["sets"][0]["tiles"].append({"file": added["file"], "title": "New"})
    r = c.put(f"/api/sets/{s['id']}/manifest", content=json.dumps(m),
              params={"base_revision": 1}, headers=CSRF)
    assert r.status_code == 200 and r.json()["tiles"] == 3
    unknown = c.post(f"/api/sets/{s['id']}/media", content=b"plain text", headers=CSRF)
    assert unknown.status_code == 415
    named = c.post(f"/api/sets/{s['id']}/media", content=b"plain text",
                   params={"ext": "txt"}, headers=CSRF)
    assert named.json()["media"].endswith(".txt")
    assert c.post(f"/api/sets/{s['id']}/media", content=b"x", params={"ext": "../x"},
                  headers=CSRF).status_code == 422


def test_add_a_tile_and_replace_a_tiles_clip(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    r = c.post(f"/api/sets/{s['id']}/tiles", content=flac("third"),
               params={"title": "Third", "base_revision": 1}, headers=CSRF)
    assert r.status_code == 200
    assert (r.json()["revision"], r.json()["tile"], r.json()["tiles"]) == (2, 2, 3)
    old = c.get(f"/api/sets/{s['id']}").json()["manifest"]["sets"][0]["tiles"][0]
    r = c.put(f"/api/sets/{s['id']}/tiles/0/file", content=flac("redder"),
              params={"base_revision": 2}, headers=CSRF)
    assert r.status_code == 200 and r.json()["revision"] == 3
    new = c.get(f"/api/sets/{s['id']}").json()["manifest"]["sets"][0]["tiles"][0]
    assert new["file"] != old["file"] and {k: v for k, v in new.items() if k != "file"} == \
        {k: v for k, v in old.items() if k != "file"}
    assert c.get(f"/api/sets/{s['id']}/media/{old['file'][6:]}").status_code == 404
    assert c.put(f"/api/sets/{s['id']}/tiles/9/file", content=flac("x"),
                 headers=CSRF).status_code == 404
    assert c.post(f"/api/sets/{s['id']}/tiles", content=flac("y"),
                  params={"base_revision": 1}, headers=CSRF).status_code == 409


def test_rename_duplicate_delete(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    other = one(c)
    r = c.post(f"/api/sets/{other['id']}/rename", json={"name": "bridge"}, headers=CSRF)
    assert r.json()["name"] == "bridge 2"  # names are told apart without case
    assert c.post(f"/api/sets/{s['id']}/rename", json={"name": "B", "base_revision": 7},
                  headers=CSRF).status_code == 409
    dup = c.post(f"/api/sets/{s['id']}/duplicate", json={}, headers=CSRF).json()
    assert (dup["name"], dup["revision"], dup["tiles"]) == ("Bridge 3", 1, 2)
    assert dup["id"] != s["id"]
    assert c.get(f"/api/sets/{dup['id']}/lsset").status_code == 200
    assert c.delete(f"/api/sets/{s['id']}", params={"base_revision": 3},
                    headers=CSRF).status_code == 409
    r = c.delete(f"/api/sets/{s['id']}", headers=CSRF)
    assert r.json() == {"deleted": s["id"], "name": "Bridge"}
    assert c.get(f"/api/sets/{s['id']}").status_code == 404
    # The copy kept its clips.
    name = c.get(f"/api/sets/{dup['id']}").json()["media"][0]["name"]
    assert c.get(f"/api/sets/{dup['id']}/media/{name}").status_code == 200


def test_a_change_cut_short_before_its_record_still_counts_as_a_revision(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    folder = tmp_path / "state" / "sets" / s["id"]
    m = json.loads((folder / "manifest.json").read_text())
    m["sets"][0]["notes"] = "written, then the power went"
    (folder / "manifest.json").write_text(json.dumps(m))
    assert c.get(f"/api/sets/{s['id']}").json()["revision"] == 2


# --- what an upload may hold ---------------------------------------------------------------


@pytest.mark.parametrize("data,needle", [
    (b"not a zip", "isn't a zip"),
    (lsset({"sets": []}, {}), "no sets"),
    (lsset({"format": "other", "sets": [{"tiles": []}]}, {}), "isn't a LeadStinger set"),
    (lsset(v3({"name": "X", "tiles": [{"file": "../outside.flac"}]}),
           {"x.flac": flac("x")}), "isn't in the file"),
    (lsset(v3({"name": "X", "tiles": [{"file": "/etc/passwd"}]}), {}), "isn't in the file"),
    (lsset(v3({"name": "X", "tiles": [{"file": "X/missing.flac"}]}), {}), "isn't in the file"),
    (lsset(v3(BRIDGE, theme_file="../t"), BRIDGE_FILES), "outside the file"),
])
def test_bad_set_files_are_refused_and_leave_nothing(tmp_path, data, needle):
    c = _client(tmp_path)
    r = upload(c, data)
    assert r.status_code == 422 and needle in r.json()["detail"], r.text
    assert c.get("/api/sets").json()["sets"] == []
    tmp = tmp_path / "state" / "sets" / ".tmp"
    assert not list(tmp.iterdir()) if tmp.is_dir() else True


def test_an_entry_outside_the_pack_is_never_written(tmp_path):
    # A zip may name "../../x"; nothing is extracted by its own name, so it lands nowhere.
    c = _client(tmp_path)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps(v3({"name": "X", "tiles": [
            {"file": "X/a.flac"}]})))
        zf.writestr("X/a.flac", flac("a"))
        zf.writestr("../../escaped.txt", b"gotcha")
    assert upload(c, buf.getvalue()).status_code == 200
    assert not list(tmp_path.rglob("escaped.txt"))


def test_a_zip_bomb_stops_at_the_cap(tmp_path):
    # 1 MB cap; the entry claims 10 bytes in its header but unpacks to 5 MB of zeros.
    c = _client(tmp_path, QC_SETS_MAX_MB="1")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(v3({"name": "X", "tiles": [
            {"file": "X/a.flac"}]})))
        zf.writestr("X/a.flac", b"fLaC" + b"\0" * (5 << 20))
    data = buf.getvalue()
    assert len(data) < 1 << 20
    r = upload(c, data)
    assert r.status_code == 413 and "unpacks to more than 1 MB" in r.json()["detail"]
    assert not list((tmp_path / "state" / "sets" / ".tmp").iterdir())


def test_a_header_that_understates_an_entry_is_a_damaged_file(tmp_path):
    c = _client(tmp_path)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(v3({"name": "X", "tiles": [
            {"file": "X/a.flac"}]})))
        zf.writestr("X/a.flac", b"fLaC" + b"\0" * (1 << 20))
    r = upload(c, _understate(buf.getvalue()))
    assert r.status_code == 422 and "damaged" in r.json()["detail"], r.text
    assert c.get("/api/sets").json()["sets"] == []


def _understate(data: bytes) -> bytes:
    """Rewrite every header's uncompressed size of X/a.flac to 10 bytes."""
    out = bytearray(data)
    name = b"X/a.flac"
    i = 0
    while (i := out.find(name, i)) != -1:
        # Local header: size at offset 22 from its signature (name at 30).
        if out[i - 30:i - 26] == b"PK\x03\x04":
            out[i - 8:i - 4] = (10).to_bytes(4, "little")
        # Central directory: size at offset 24 (name at 46).
        if out[i - 46:i - 42] == b"PK\x01\x02":
            out[i - 22:i - 18] = (10).to_bytes(4, "little")
        i += 1
    return bytes(out)


def test_a_body_over_the_cap_is_413_and_none_is_400(tmp_path):
    c = _client(tmp_path, QC_SETS_MAX_MB="0.001")
    assert upload(c, b"x" * 2000).status_code == 413
    assert upload(c, b"").status_code == 400
    off = _client(tmp_path / "off", QC_SETS_MAX_MB="0")
    assert upload(off, b"x").status_code == 503


def test_too_many_sets_or_tiles(tmp_path):
    store = sets_mod.SetStore(tmp_path, sets_mod.Limits(max_sets=1, max_tiles=1))
    f = tmp_path / "f.lsset"
    f.write_bytes(lsset(v3(BRIDGE, BRIDGE), BRIDGE_FILES))
    with pytest.raises(sets_mod.SetError, match="at most 1 are allowed"):
        store.upload(f)
    f.write_bytes(lsset(v3(BRIDGE), BRIDGE_FILES))
    with pytest.raises(sets_mod.SetError, match="more than 1 tiles"):
        store.upload(f)


# --- scopes --------------------------------------------------------------------------------


def _pair(c: TestClient, scopes: list[str] | None) -> str:
    body = {"name": "LeadStinger", "host": "laptop"}
    if scopes is not None:
        body["scopes"] = scopes
    req = c.post("/api/pair", json=body, headers=CSRF).json()
    assert c.post(f"/api/pair/{req['id']}/approve", headers=CSRF).status_code == 200
    return c.get(f"/api/pair/{req['id']}",
                 headers={"X-Pair-Secret": req["poll_secret"]}).json()["token"]


def test_a_new_empty_set_for_the_editor_to_fill(tmp_path):
    c = _client(tmp_path)
    a = c.post("/api/sets/new", json={}, headers=CSRF).json()
    b = c.post("/api/sets/new", json={"name": "set", "columns": 6}, headers=CSRF).json()
    assert (a["name"], a["revision"], a["tiles"], a["bytes"]) == ("Set", 1, 0, 0)
    assert b["name"] == "set 2"  # a taken name gets a number, told apart without case
    got = c.get(f"/api/sets/{b['id']}").json()
    assert got["manifest"] == {"format": "leadstinger-set", "version": 3, "app": "QuipClipper",
                               "sets": [{"name": "set 2", "columns": 6, "tiles": []}]}
    assert got["media"] == []
    assert c.post("/api/sets/new", json={"columns": 0}, headers=CSRF).status_code == 422
    assert c.post("/api/sets/new", json={"name": ""}, headers=CSRF).status_code == 422
    # The editor fills it: a clip, then a manifest naming it.
    media = c.post(f"/api/sets/{a['id']}/media", content=flac("n"), headers=CSRF).json()
    manifest = c.get(f"/api/sets/{a['id']}").json()["manifest"]
    manifest["sets"][0]["tiles"].append({"file": media["file"], "title": "New"})
    r = c.put(f"/api/sets/{a['id']}/manifest", params={"base_revision": 1},
              content=json.dumps(manifest), headers=CSRF)
    assert (r.json()["revision"], r.json()["tiles"]) == (2, 1)
    # A set with no tiles downloads as a set file too.
    assert c.get(f"/api/sets/{b['id']}/lsset").status_code == 200


def test_sets_read_and_sets_write_scopes_and_a_full_token(tmp_path):
    c = _client(tmp_path)
    s = one(c)
    sid = s["id"]
    media = c.get(f"/api/sets/{sid}").json()["media"][0]["name"]
    reader, writer, full = _pair(c, ["sets.read"]), _pair(c, ["sets.write"]), _pair(c, None)
    data = lsset(v3(BRIDGE), BRIDGE_FILES)

    def as_(token):
        return {"X-API-Key": token}

    for path in ("/api/sets", f"/api/sets/{sid}", f"/api/sets/{sid}/media/{media}",
                 f"/api/sets/{sid}/lsset"):
        assert c.get(path, headers=as_(reader)).status_code == 200, path
        assert c.get(path, headers=as_(writer)).status_code == 403, path
        assert c.get(path, headers=as_(full)).status_code == 200, path
    assert c.post("/api/sets", content=data, headers=as_(reader)).status_code == 403
    assert c.post("/api/sets", content=data, headers=as_(writer)).status_code == 200
    assert c.post("/api/sets", content=data, headers=as_(full)).status_code == 200
    w = as_(writer)
    assert c.post(f"/api/sets/{sid}/rename", json={"name": "W"}, headers=w).status_code == 200
    assert c.post(f"/api/sets/{sid}/tiles", content=flac("t"), headers=w).status_code == 200
    assert c.post(f"/api/sets/{sid}/media", content=flac("m"), headers=w).status_code == 200
    assert c.put(f"/api/sets/{sid}/tiles/0/file", content=flac("f"),
                 headers=w).status_code == 200
    assert c.post(f"/api/sets/{sid}/tiles/0/id", headers=w).status_code == 200
    assert c.post(f"/api/sets/{sid}/tiles/0/id", headers=as_(reader)).status_code == 403
    assert c.post(f"/api/sets/{sid}/duplicate", json={}, headers=w).status_code == 200
    assert c.post("/api/sets/new", json={}, headers=as_(reader)).status_code == 403
    assert c.post("/api/sets/new", json={}, headers=w).status_code == 200
    assert c.put(f"/api/sets/{sid}", content=data, params={"base_revision": 4},
                 headers=w).status_code == 200
    assert c.delete(f"/api/sets/{sid}", headers=as_(reader)).status_code == 403
    assert c.delete(f"/api/sets/{sid}", headers=w).status_code == 200
    # Nothing else opens to them.
    assert c.get("/api/clips", headers=as_(reader)).status_code == 403
    assert c.get("/api/clips", headers=w).status_code == 403


# --- a set made from cut lines --------------------------------------------------------------


def test_a_leadstinger_set_job_can_keep_its_set_here(tmp_path):
    from unittest.mock import patch

    from waits import wait_job

    media = tmp_path / "media"
    media.mkdir()
    (media / "movie.mkv").write_bytes(b"")
    c = _client(tmp_path, QC_MEDIA_ROOTS=str(media))

    def fake_cut(src, rng, **kw):
        out = Path(kw["out"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(flac("cut"))
        return out

    with patch("quipclipper_web.app.cut_clip", side_effect=fake_cut):
        r = c.post("/api/leadstinger/set", headers=CSRF, json={
            "name": "Movie", "hosted": True,
            "items": [{"path": str(media / "movie.mkv"), "start": 3, "end": 5,
                       "title": "Line", "before": 2}]})
        assert r.status_code == 200, r.text
        job = wait_job(c, r.json()["job_id"])
    assert job["status"] == "done", job
    hosted = job["result"]["set"]
    assert (hosted["name"], hosted["tiles"], hosted["revision"]) == ("Movie", 1, 1)
    assert job["files"][0]["name"] == "Movie.lsset"  # the set file is still made
    tile = c.get(f"/api/sets/{hosted['id']}").json()["manifest"]["sets"][0]["tiles"][0]
    assert (tile["title"], tile["trim_start"], tile["trim_end"]) == ("Line", 2.0, 4.0)
    assert tile["file"].startswith("media/")
