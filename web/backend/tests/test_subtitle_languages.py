"""Subtitle languages in the web app: any code of a language finds its subtitles."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from quipclipper import subtitles as subs
from quipclipper.languages import is_tag
from quipclipper_web import jellyfin, media_links, youtube_items

APP_JS = Path(__file__).resolve().parents[2] / "frontend" / "app.js"


def _sub(index, lang, path=None) -> dict:
    return {"Type": "Subtitle", "Index": index, "Language": lang, "Path": path,
            "IsExternal": path is not None}


@pytest.mark.parametrize("asked, listed", [("es", "spa"), ("ja", "jpn"), ("de", "ger"),
                                           ("de", "deu"), ("fr", "fre"), ("zh", "chi"),
                                           ("pt", "pt-br"), ("ger", "deu")])
def test_jellyfins_stream_is_found_by_any_code(asked, listed):
    streams = [_sub(2, "eng"), _sub(3, listed), _sub(4, listed, f"/m/Movie.{asked}.srt")]
    pick = jellyfin.pick_subtitle
    assert pick(streams, asked)[0]["Index"] == 3
    assert pick(streams, asked, track=1) == (streams[1], "track")
    assert pick(streams, asked, sidecar=f"Movie.{asked}.srt") == (streams[2], "sidecar")
    assert pick(streams[:1], asked)[0] is None


def test_a_stream_already_on_counts_by_language_but_not_in_another_region():
    assert jellyfin._is_full(_sub(3, "spa"), "es")
    assert jellyfin._is_full(_sub(3, "por"), "pt-br")
    assert not jellyfin._is_full(_sub(3, "pt-pt"), "pt-br")
    assert not jellyfin._is_full(_sub(3, "est"), "es")


def test_a_media_link_finds_the_sidecar_and_the_track_by_any_code(tmp_path, monkeypatch):
    film = tmp_path / "Film.mkv"
    tracks = [subs.SubtitleTrack(0, "subrip", "und", None),
              subs.SubtitleTrack(1, "subrip", "ger", None)]
    monkeypatch.setattr(subs, "list_embedded_tracks", lambda v: tracks)
    for name in ("Film.es.srt", "Film.pt-BR.srt", "Film.pt-PT.srt"):
        (tmp_path / name).touch()
    got = {want: media_links.pick_subtitles(film, want)
           for want in ("spa", "de", "pt-PT", "pob", "jpn")}
    assert got == {"spa": {"x": str(tmp_path / "Film.es.srt")}, "de": {"t": 1},
                   "pt-PT": {"x": str(tmp_path / "Film.pt-PT.srt")},
                   "pob": {"x": str(tmp_path / "Film.pt-BR.srt")}, "jpn": None}


def test_youtube_is_asked_for_two_letter_tags():
    assert youtube_items._yt_lang_tags(["eng", "ger", "pt-BR", "bul"]) \
        == ["en", "eng", "de", "ger", "pt-BR", "bg", "bul"]


@pytest.mark.skipif(not APP_JS.exists() or shutil.which("node") is None,
                    reason="needs web/frontend and node")
def test_the_page_reads_a_sidecars_language_as_the_server_does():
    js = APP_JS.read_text()
    fns = [re.search(rf"^function {n}\(.*?^}}", js, re.M | re.S).group(0)
           for n in ("playOnLang", "sidecarLang")]
    # The page sends the language with its script and region; the server compares them.
    want = {"es": "es", "hi.en": "en", "hi": "hi", "pt-BR": "pt-br", "hi.pt-BR": "pt-br",
            "pt_BR": "pt-br", "es-419": "es-419", "zh-Hant": "zh-hant",
            "zh-Hant-TW": "zh-hant-tw", "zh-yue": "zh", "fr-forced": "fr", "en-sdh": "en",
            "forced.ger": "ger", "commentary.en": "en", "sdh": "", "english": "", "und": ""}
    names = [f"Film.{tag}.srt" for tag in want]
    out = subprocess.run(["node", "-e", "\n".join(fns) + f"\nconsole.log(JSON.stringify("
                          f'{json.dumps(names)}.map((n) => sidecarLang("/m/Film.mkv", n))))'],
                         capture_output=True, text=True, check=True).stdout
    assert dict(zip(want, json.loads(out))) == want
    for name, lang in zip(names, want.values()):
        read = subs.sidecar_language("/m/Film.mkv", name)
        assert not lang or (subs.lang_matches(read, lang) and is_tag(lang)), name
