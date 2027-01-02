"""Language tags, compared by the language they name.

One language has up to four codes: Spanish is ``es`` (ISO 639-1) and ``spa`` (639-2 and
639-3), German ``de``, ``deu`` (639-2/T, 639-3) and ``ger`` (639-2/B). File names, containers,
ffprobe and Jellyfin each use their own, so every comparison goes through here.
"""

from __future__ import annotations

import re

# Every language with a two-letter code, by the Library of Congress's ISO 639-2 list
# (https://www.loc.gov/standards/iso639-2/): the 639-1 code, the 639-2/T one (also the 639-3
# one), the 639-2/B one where it differs, then withdrawn codes old files still carry. Bokmål
# is under _FORMS.
_SAME = """
    aa aar, ab abk, ae ave, af afr, ak aka, am amh, an arg, ar ara, as asm, av ava, ay aym,
    az aze, ba bak, be bel, bg bul, bi bis, bm bam, bn ben, bo bod tib, br bre, bs bos,
    ca cat, ce che, ch cha, co cos, cr cre, cs ces cze, cu chu, cv chv, cy cym wel, da dan,
    de deu ger, dv div, dz dzo, ee ewe, el ell gre, en eng, eo epo, es spa, et est,
    eu eus baq, fa fas per, ff ful, fi fin, fj fij, fo fao, fr fra fre, fy fry, ga gle,
    gd gla, gl glg, gn grn, gu guj, gv glv, ha hau, he heb iw, hi hin, ho hmo, hr hrv scr,
    ht hat, hu hun, hy hye arm, hz her, ia ina, id ind in, ie ile, ig ibo, ii iii, ik ipk,
    io ido, is isl ice, it ita, iu iku, ja jpn, jv jav jw, ka kat geo, kg kon, ki kik,
    kj kua, kk kaz, kl kal, km khm, kn kan, ko kor, kr kau, ks kas, ku kur, kv kom, kw cor,
    ky kir, la lat, lb ltz, lg lug, li lim, ln lin, lo lao, lt lit, lu lub, lv lav, mg mlg,
    mh mah, mi mri mao, mk mkd mac, ml mal, mn mon, mr mar, ms msa may, mt mlt, my mya bur,
    na nau, nd nde, ne nep, ng ndo, nl nld dut, nn nno, no nor, nr nbl, nv nav,
    ny nya, oc oci, oj oji, om orm, or ori, os oss, pa pan, pi pli, pl pol, ps pus, pt por,
    qu que, rm roh, rn run, ro ron rum mo mol, ru rus, rw kin, sa san, sc srd, sd snd,
    se sme, sg sag, si sin, sk slk slo, sl slv, sm smo, sn sna, so som, sq sqi alb,
    sr srp scc, ss ssw, st sot, su sun, sv swe, sw swa, ta tam, te tel, tg tgk, th tha,
    ti tir, tk tuk, tl tgl, tn tsn, to ton, tr tur, ts tso, tt tat, tw twi, ty tah, ug uig,
    uk ukr, ur urd, uz uzb, ve ven, vi vie, vo vol, wa wln, wo wol, xh xho, yi yid ji,
    yo yor, za zha, zh zho chi, zu zul
"""

# Codes for one form of a language above, as its code and a subtag: the 639-3 code of the
# standard form where 639-1 names a group (Mandarin for Chinese), Bokmål, Filipino, and the
# names subtitle sites and Jellyfin give Brazilian and European Portuguese.
_FORMS = {
    "arb": "ar-arb", "cmn": "zh-cmn", "ekk": "et-ekk", "fil": "tl-fil", "lvs": "lv-lvs",
    "nb": "no-nb", "nob": "no-nb", "pes": "fa-pes", "swh": "sw-swh", "zsm": "ms-zsm",
    "pb": "pt-br", "pob": "pt-br", "pop": "pt-pt",
}

_LANGUAGE = {code: group.split()[0] for group in _SAME.split(",") for code in group.split()}

# A language tag as BCP 47 writes one: a language (``pt``, ``spa``), then any of an extended
# language (``zh-yue``), a script (``zh-Hant``), a region (``pt-BR``, ``es-419``) and variants
# (``de-1996``), in that order. No extensions or private use (``-u-…``, ``x-…``).
_TAG_RE = re.compile(r"(?:[a-z]{2,3}(?:-[a-z]{3}){0,3}|[a-z]{4,8})(?:-[a-z]{4})?"
                     r"(?:-(?:[a-z]{2}|[0-9]{3}))?(?:-(?:[a-z0-9]{5,8}|[0-9][a-z0-9]{3}))*",
                     re.IGNORECASE | re.ASCII)
TAG_MAX = 35  # the longest RFC 5646 (4.4.1) asks anyone to make room for


def is_tag(tag: str) -> bool:
    """Whether ``tag`` is written as a language tag is; not whether the language exists."""
    return len(tag) <= TAG_MAX and _TAG_RE.fullmatch(tag) is not None


def _parse(tag: str | None) -> tuple[str, str | None, str]:
    """A tag in lower case with hyphens, its language's first code (None when the table
    doesn't know it) and its subtags: ``pt_BR`` is ``("pt-br", "pt", "br")``."""
    tag = str(tag or "").strip().lower().replace("_", "-")
    base, _, rest = tag.partition("-")
    if base in _FORMS:
        base, _, form = _FORMS[base].partition("-")
        rest = rest or form
    return tag, _LANGUAGE.get(base), rest


def lang_matches(tag: str | None, want: str | None) -> bool:
    """Whether two language tags name the same language: ``es`` and ``spa``, ``ger`` and
    ``deu``, ``pt-BR`` and ``por``. Case and region or script subtags don't count.

    When the table doesn't know one of them (``english``, ``enm``), they match when either
    starts with the other. An empty tag matches nothing; ``und`` is such an unknown tag, so
    callers decide what untagged means."""
    a, lang_a, _ = _parse(tag)
    b, lang_b, _ = _parse(want)
    if not a or not b:
        return False
    if lang_a and lang_b:
        return lang_a == lang_b
    return a.startswith(b) or b.startswith(a)


def region_gap(tag: str | None, want: str | None) -> int:
    """How far apart two tags of one language are in region, script or form: 0 the same
    (``pob`` and ``pt-BR``), 1 when only one names any (``por`` and ``pt-BR``), 2 when they
    name different ones (``pt-PT`` and ``pt-BR``). 0 for tags the table doesn't know."""
    _, lang_a, a = _parse(tag)
    _, lang_b, b = _parse(want)
    if not lang_a or not lang_b or a == b:
        return 0
    if not a or not b:
        return 1
    return 1 if a.startswith(b + "-") or b.startswith(a + "-") else 2


def names_region(tag: str | None) -> bool:
    """Whether a tag names a region, script or form of its language: ``pt-BR`` and ``pob``
    do, ``pt`` and ``por`` don't."""
    return bool(_parse(tag)[2])


def two_letter(tag: str) -> str | None:
    """The two-letter code for a plain three-letter one (``ger`` is ``de``), else None."""
    tag = tag.strip().lower()
    return _LANGUAGE.get(tag) if len(tag) == 3 else None
