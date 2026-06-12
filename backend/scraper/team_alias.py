"""
Alias nama tim lintas-sumber (FotMob, 1xBet, dll) — SATU sumber kebenaran.

Masalah: nama NT/klub beda antar situs ("United States" ESPN vs "USA" FotMob/1xBet,
"Turkey" vs "Turkiye", "South Korea" vs "Korea Republic"). Fuzzy mentah
SequenceMatcher("united states","usa")≈0.3 → resolver menolak match yang benar.

Dipakai oleh resolver odds/lineup (oneXbet_odds, fotmob_match) via:
  - team_fuzzy(a, b)      : ratio TAHAN-alias (alias dulu, lalu substring-boost)
  - search_terms(h, a)    : term pencarian berjenjang (incl alias + away-only)

Tambah entri bila ketemu nama yang gagal resolve — key & value lower-case.
"""
from difflib import SequenceMatcher

# our display name (ESPN) -> ejaan alternatif umum di situs odds/FotMob
_ALIASES = {
    "united states": "usa",
    "turkey": "turkiye",
    "south korea": "korea republic",
    "north korea": "korea dpr",
    "ivory coast": "cote d'ivoire",
    "czech republic": "czechia",
    "china pr": "china",
    "china": "china pr",
    "ir iran": "iran",
    "iran": "ir iran",
    "cape verde": "cabo verde",
    "republic of ireland": "ireland",
    "bosnia and herzegovina": "bosnia",
    "uae": "united arab emirates",
}


def _norm(s: str) -> str:
    s = (s or "").lower().strip()
    return _ALIASES.get(s, s)


def team_fuzzy(a: str, b: str) -> float:
    """Ratio nama tim tahan-alias. Substring (mis. 'usa' in 'usa') → boost 0.92."""
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    r = SequenceMatcher(None, a, b).ratio()
    return max(r, 0.92) if (a in b or b in a) else r


def _w1(s: str) -> str:
    return (s or "").replace("-", " ").split()[0] if (s or "").strip() else s


def search_terms(home: str, away: str) -> list[str]:
    """Term pencarian berjenjang, dedup jaga-urutan. Sertakan alias + away-only
    (search FotMob/1xBet kadang cuma nemu lewat nama away, mis. 'Paraguay')."""
    ah, aa = _norm(home), _norm(away)
    cands = [f"{home} {away}", f"{ah} {aa}", f"{_w1(home)} {_w1(away)}",
             home, ah, away, aa]
    out: list[str] = []
    for t in cands:
        t = (t or "").strip()
        if t and t not in out:
            out.append(t)
    return out
