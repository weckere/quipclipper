"""Language tags compare by the language they name, whichever code each side uses."""

from itertools import product

import pytest

from quipclipper.languages import (
    _FORMS, _LANGUAGE, is_tag, lang_matches, names_region, region_gap, two_letter,
)
from quipclipper.subtitles import SubtitleTrack, best_track, find_sidecar

# Every language whose bibliographic (639-2/B) and terminological (639-2/T) codes differ.
B_AND_T = """sq sqi alb, hy hye arm, eu eus baq, my mya bur, zh zho chi, cs ces cze, nl nld dut,
fr fra fre, ka kat geo, de deu ger, el ell gre, is isl ice, mk mkd mac, mi mri mao,
ms msa may, fa fas per, ro ron rum, sk slk slo, bo bod tib, cy cym wel"""
COMMON = """en eng, es spa, ja jpn, ko kor, it ita, pt por, ru rus, sv swe, da dan, no nor nob nb,
fi fin, pl pol, ar ara arb, hi hin, tr tur, he heb iw, hu hun, id ind in, th tha, uk ukr,
vi vie, bg bul, hr hrv scr, sr srp scc, sl slv, lt lit, lv lav lvs, et est ekk, tl tgl fil"""


@pytest.mark.parametrize("group", [g.split() for g in f"{B_AND_T}, {COMMON}".split(",")],
                         ids=lambda g: g[0])
def test_every_code_of_a_language_matches_every_other(group):
    for a, b in product(group, group):
        assert lang_matches(a, b) and lang_matches(a.upper(), b), (a, b)


def test_no_code_is_listed_twice_and_every_form_belongs_to_a_language():
    from quipclipper import languages
    codes = languages._SAME.replace(",", " ").split()
    assert len(codes) == len(set(codes)) == len(_LANGUAGE)
    assert not set(_FORMS) & set(codes)
    assert {f.partition("-")[0] for f in _FORMS.values()} <= set(codes)


@pytest.mark.parametrize("a, b", [
    ("pt-BR", "por"), ("pt_BR", "pt-PT"), ("zh-Hans", "chi"), ("zh-Hant-TW", "zho"),
    ("es-419", "spa"), ("pob", "por"), ("cmn", "zh"), ("en-US", "eng")])
def test_regions_and_scripts_dont_count(a, b):
    assert lang_matches(a, b) and lang_matches(b, a)


@pytest.mark.parametrize("a, b", [
    ("es", "est"), ("es", "et"), ("de", "nld"), ("zh", "zha"), ("ar", "arg"), ("fi", "fil"),
    ("ch", "chi"), ("ja", "jav"), ("nn", "nb"), ("eng", "spa")])
def test_other_languages_dont_match_even_when_one_code_starts_with_the_other(a, b):
    assert not lang_matches(a, b) and not lang_matches(b, a)


def test_an_unknown_tag_still_matches_by_prefix():
    assert lang_matches("english", "en") and lang_matches("en", "enm")
    assert lang_matches("tlh", "TLH") and lang_matches("spanish", "spa")
    assert not lang_matches("spanish", "es") and not lang_matches("und", "eng")
    for empty in ("", None):
        assert not lang_matches(empty, "en") and not lang_matches("en", empty)


def test_region_gap():
    assert region_gap("pob", "pt-BR") == region_gap("ger", "de") == region_gap("x", "y") == 0
    assert region_gap("por", "pt-BR") == region_gap("zh-Hans-CN", "zh-Hans") == 1
    assert region_gap("pt-PT", "pob") == region_gap("zh-Hant", "zh-Hans") == 2


def test_two_letter():
    assert [two_letter(t) for t in ("ger", "DEU", "spa", "de", "pt-BR", "tlh")] \
        == ["de", "de", "es", None, None, None]


def _tracks(*langs):
    return [SubtitleTrack(i, "subrip", lang, None) for i, lang in enumerate(langs)]


@pytest.mark.parametrize("langs, tracks, best", [
    ("es", ("eng", "spa"), 1),
    ("de,en", ("eng", "ger"), 1),
    ("jpn,en", ("en", "ja"), 1),
    ("es", ("est", "spa"), 1),                      # "est" starts with "es": Estonian
    ("zh-Hant", ("eng", "zh-Hans", "zh-Hant"), 2),   # the script asked for
    ("zh-Hant", ("eng", "zh-Hans"), 1),             # else the other one
    ("zh-Hant,en,zh-Hans", ("zh-Hans", "eng"), 1),  # named itself, so in its own place
    ("por", ("pob", "por"), 1),
    ("pt-BR", ("por", "pob"), 1),
])
def test_auto_selection_goes_by_language(langs, tracks, best):
    assert best_track(_tracks(*tracks), langs).index == best


def test_a_sidecar_is_found_by_any_code_of_its_language(tmp_path):
    video = tmp_path / "movie.mkv"
    for tag in ("en", "es", "ger", "pt-BR"):
        (tmp_path / f"movie.{tag}.srt").touch()
    found = {want: find_sidecar(video, want).name for want in ("spa", "deu", "de", "por")}
    assert found == {"spa": "movie.es.srt", "deu": "movie.ger.srt", "de": "movie.ger.srt",
                     "por": "movie.pt-BR.srt"}


def test_names_region():
    assert all(map(names_region, ("pt-BR", "pob", "zh_Hant", "es-419")))
    assert not any(map(names_region, ("pt", "por", "", None, "english")))


def test_is_tag():
    for tag in ("es", "spa", "english", "pt-BR", "zh-Hant", "zh-hant-tw", "es-419", "zh-yue",
                "de-1996", "sl-rozaj-biske", "zh-cmn-Hans-CN"):
        assert is_tag(tag), tag
    for tag in ("", "e", "419", "e n", "es ", "es\n", "pt_BR", "es-41", "es-", "-es", "es--419",
                "es-419-MX", "pt-BR-Latn", "x-mine", "../es", "eſ", "englishes",
                "de" + "-abcde" * 6):
        assert not is_tag(tag), tag
