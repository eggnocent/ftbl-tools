"""
Alias nama tim lintas-sumber (FotMob, 1xBet, dll) — SATU sumber kebenaran.

Masalah: nama NT/klub beda antar situs ("United States" ESPN vs "USA" FotMob/1xBet,
"Turkey" vs "Turkiye", "South Korea" vs "Korea Republic"). Fuzzy mentah
SequenceMatcher("united states","usa")≈0.3 → resolver menolak match yang benar.

Dipakai oleh resolver odds/lineup (oneXbet_odds, fotmob_match) via:
  - team_fuzzy(a, b, league=None) : ratio tahan-alias (opsional scoped per liga)
  - search_terms(h, a, league=None) : term pencarian berjenjang

Tambah entri bila ketemu nama yang gagal resolve — key & value lower-case.
"""
from difflib import SequenceMatcher
import re
import unicodedata

# Normalisasi nama tim ke bentuk kanonik bersama. KUNCI = ejaan apa pun yang
# mungkin muncul (ESPN/FotMob/1xBet), NILAI = token kanonik. Semua varian satu
# tim HARUS map ke nilai sama (jangan circular: cukup satu arah ke kanonik).
# Diaudit thd 54 peserta WC 2026 — 5 nama beda lintas-sumber (lihat tabel commit).
_ALIASES = {
    # WC 2026 — terverifikasi beda ESPN vs FotMob/1xBet
    "united states": "usa",
    "türkiye": "turkiye",
    "turkey": "turkiye",
    "bosnia-herzegovina": "bosnia",
    "bosnia and herzegovina": "bosnia",
    "congo dr": "dr congo",
    "ir iran": "iran",
    # umum NT lain (jaga-jaga utk qualifier/Nations League)
    "south korea": "korea republic",
    "north korea": "korea dpr",
    "ivory coast": "cote d'ivoire",
    "czech republic": "czechia",
    "china pr": "china",
    "cape verde": "cabo verde",
    "republic of ireland": "ireland",
    "uae": "united arab emirates",
    # Danish Superliga — FotMob uses club abbreviations in fixture search.
    # Without these, `Odense Boldklub` is fuzzy-matched to Vejle (0.76) and
    # must be rejected by the provider-ID ownership guard.
    "odense boldklub": "ob",
    "ob": "ob",
}

# Provider spellings seen in Danish Superliga feeds.  Keep this scoped to the
# league: short names such as "OB" and "AGF" are not globally safe aliases.
_LEAGUE_ALIASES = {
    "danish superliga": {
        "fc kopenhagen": "copenhagen",
        "fc kopenhavn": "copenhagen",
        "fc kobenhavn": "copenhagen",
        "fc copenhagen": "copenhagen",
        "copenhagen": "copenhagen",
        "fc nordsjaelland": "nordsjaelland",
        "nordsjaelland": "nordsjaelland",
        "fc midtjylland": "midtjylland",
        "midtjylland": "midtjylland",
        "brondby if": "brondby",
        "brondby": "brondby",
        "sonderjyske fodbold": "sonderjyske",
        "sonderjyske": "sonderjyske",
        "lyngby boldklub": "lyngby",
        "lyngby": "lyngby",
        "vejle boldklub": "vejle",
        "vejle": "vejle",
        "odense boldklub": "ob",
        "ob": "ob",
        "aalborg bk": "aalborg",
        "aalborg": "aalborg",
        "aab": "aalborg",
        "viborg ff": "viborg",
        "viborg": "viborg",
        "randers fc": "randers",
        "randers": "randers",
        "silkeborg if": "silkeborg",
        "silkeborg": "silkeborg",
        "fc fredericia": "fredericia",
        "fredericia": "fredericia",
        "ac horsens": "horsens",
        "horsens": "horsens",
        "agf": "agf",
    }
}


def _fold(s: str) -> str:
    """Lowercase, remove diacritics/punctuation, and collapse whitespace."""
    # These letters do not decompose under Unicode NFKD (notably Danish ø).
    raw = (s or "").lower().translate(str.maketrans({"ø": "o", "æ": "ae", "å": "a"}))
    raw = unicodedata.normalize("NFKD", raw)
    raw = "".join(ch for ch in raw if not unicodedata.combining(ch))
    raw = raw.lower().replace("&", " and ")
    folded = re.sub(r"[^a-z0-9]+", " ", raw).strip()
    return re.sub(r"\bf\s+c\b", "fc", folded)


_ALIASES_FOLDED = {_fold(k): _fold(v) for k, v in _ALIASES.items()}
_LEAGUE_ALIASES_FOLDED = {
    _fold(league): {_fold(k): _fold(v) for k, v in aliases.items()}
    for league, aliases in _LEAGUE_ALIASES.items()
}

_CLUB_MARKERS = {"fc", "cf", "sc", "afc", "fk", "if", "bk"}


def _league_uses_provider_normalization(league: str | None) -> bool:
    if not league:
        return False
    # Lazy import avoids making the alias module part of ESPN scraper startup
    # dependency while still using the canonical tier registries.
    from backend.scraper.espn import TIER_B_LEAGUES
    from backend.scraper.espn import TIER_A_LEAGUES
    return league in TIER_A_LEAGUES or league in TIER_B_LEAGUES


def _tiered_norm(value: str) -> str:
    """Remove provider-only club markers, scoped to Tier-A/B resolution."""
    words = value.split()
    while words and words[0] in _CLUB_MARKERS:
        words.pop(0)
    while words and words[-1] in _CLUB_MARKERS:
        words.pop()
    return " ".join(words)


def _norm(s: str, league: str | None = None) -> str:
    folded = _fold(s)
    global_value = _ALIASES_FOLDED.get(folded, folded)
    league_aliases = _LEAGUE_ALIASES_FOLDED.get(_fold(league or ""), {})
    value = league_aliases.get(folded, league_aliases.get(global_value, global_value))
    return _tiered_norm(value) if _league_uses_provider_normalization(league) else value


def team_fuzzy(a: str, b: str, league: str | None = None) -> float:
    """Ratio nama tim tahan-alias. Substring (mis. 'usa' in 'usa') → boost 0.92."""
    a, b = _norm(a, league), _norm(b, league)
    if not a or not b:
        return 0.0
    r = SequenceMatcher(None, a, b).ratio()
    return max(r, 0.92) if (a in b or b in a) else r


def _w1(s: str) -> str:
    return (s or "").replace("-", " ").split()[0] if (s or "").strip() else s


def search_terms(home: str, away: str, league: str | None = None) -> list[str]:
    """Term pencarian berjenjang, dedup jaga-urutan. Sertakan alias + away-only
    (search FotMob/1xBet kadang cuma nemu lewat nama away, mis. 'Paraguay')."""
    ah, aa = _norm(home, league), _norm(away, league)
    cands = [f"{home} {away}", f"{ah} {aa}", f"{_w1(home)} {_w1(away)}",
             home, ah, away, aa]
    out: list[str] = []
    for t in cands:
        t = (t or "").strip()
        if t and t not in out:
            out.append(t)
    return out
