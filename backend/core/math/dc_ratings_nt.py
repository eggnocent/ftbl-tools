"""
FASE 1 — Data layer untuk rating opponent-adjusted National Team.

Masalah yang dipecahkan (lihat audit match 15768 Canada vs Bosnia): λ NT sekarang
= rata-rata gol mentah tanpa koreksi kekuatan lawan. Tim dari konfederasi kuat
(UEFA) keliatan unggul lawan tim konfederasi lemah (CONCACAF) hanya karena gol
mentah-nya lebih tinggi — padahal lawan-nya beda kelas. Strength-of-schedule
absen (Marttinen 2001).

Modul ini TIDAK mem-fit rating (itu Fase 2). Tugasnya menyusun POOL match NT
lintas-kompetisi & lintas-konfederasi jadi rows bersih siap-MLE, plus metadata
yang dibutuhkan MLE NT-aware: bobot kompetisi, flag neutral-venue, konfederasi
tiap tim. Konektivitas graf sudah diverifikasi (265 jembatan lintas-konfederasi,
10/10 pasangan konfederasi terhubung → skala antar-konfederasi identifiable).

Keputusan desain kunci (dari scoping):
- Friendly weight = 0.35 NONZERO (BUKAN 0 spt recompute_nt_stats). Friendly =
  798 match, mayoritas jembatan lintas-konfederasi. Nol-kan = putus konektivitas.
- Neutral venue (turnamen single-host) → MLE harus matikan home_adv di sini.
  Tabel matches tak punya kolom neutral → derive dari nama liga.
- Pool PENUH + time-decay, BUKAN last-5. Last-5 mayoritas intra-konfederasi →
  buang jembatan → graf pecah. Recency dihormati lewat ξ (Fase 2), bukan cliff.
"""
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

# ── Kompetisi NT (nama liga persis di tabel matches) ─────────────────────────
_NT_LEAGUES: set[str] = {
    "FIFA Friendlies", "FIFA World Cup",
    "UEFA Nations League", "CONCACAF Nations League",
    "UEFA WC Qualifiers", "CAF WC Qualifiers", "AFC WC Qualifiers",
    "CONCACAF WC Qualifiers", "CONMEBOL WC Qualifiers", "OFC WC Qualifiers",
    "EURO", "Copa America", "Africa Cup of Nations", "AFC Asian Cup",
}

# Turnamen single-host → mayoritas match di venue netral utk KEDUA tim.
# MLE NT (Fase 2) men-nol-kan home_adv utk match dari liga ini. (Host-nation
# advantage = refinement Fase 2+; mayoritas laga turnamen netral utk dua-duanya.)
_NEUTRAL_LEAGUES: set[str] = {
    "FIFA World Cup", "EURO", "Copa America",
    "Africa Cup of Nations", "AFC Asian Cup",
}

# Bobot pentingnya kompetisi (bias-variance: stakes tinggi = sinyal bersih).
# Friendly 0.35 = JEMBATAN, jangan 0. Nations League 0.75 (stakes menengah).
_COMP_WEIGHT_NT: dict[str, float] = {
    "FIFA World Cup": 1.0, "EURO": 1.0, "Copa America": 1.0,
    "Africa Cup of Nations": 1.0, "AFC Asian Cup": 1.0,
    "UEFA WC Qualifiers": 1.0, "CAF WC Qualifiers": 1.0,
    "AFC WC Qualifiers": 1.0, "CONCACAF WC Qualifiers": 1.0,
    "CONMEBOL WC Qualifiers": 1.0, "OFC WC Qualifiers": 1.0,
    "UEFA Nations League": 0.75, "CONCACAF Nations League": 0.75,
    "FIFA Friendlies": 0.35,
}

# ── Peta konfederasi (dasar prior hierarkis Fase 2) ──────────────────────────
# Menutup 218 tim di pool NT. Key = nama ESPN apa adanya; lookup di-normalisasi
# via team_alias agar varian ejaan ("USA"/"United States") resolve.
_UEFA = {
    "Netherlands", "France", "Spain", "Croatia", "England", "Germany",
    "Switzerland", "Portugal", "Denmark", "Serbia", "Italy", "Belgium",
    "Türkiye", "Turkiye", "Poland", "Romania", "Slovakia", "Ukraine",
    "Slovenia", "Czechia", "Albania", "Austria", "Scotland", "Wales",
    "Kazakhstan", "Hungary", "Republic of Ireland", "Sweden", "Andorra",
    "Georgia", "North Macedonia", "Northern Ireland", "Cyprus", "Liechtenstein",
    "Moldova", "Norway", "Montenegro", "Gibraltar", "Bulgaria", "Belarus",
    "Azerbaijan", "Armenia", "Kosovo", "Finland", "Luxembourg", "Iceland",
    "Malta", "Greece", "Russia", "San Marino", "Faroe Islands", "Israel",
    "Bosnia and Herzegovina", "Bosnia-Herzegovina", "Latvia", "Lithuania", "Estonia",
}
_CONMEBOL = {
    "Argentina", "Brazil", "Ecuador", "Uruguay", "Colombia", "Bolivia",
    "Venezuela", "Chile", "Paraguay", "Peru",
}
_CONCACAF = {
    "Panama", "United States", "USA", "Mexico", "Jamaica",
    "Trinidad and Tobago", "Canada", "Guatemala", "Costa Rica", "Nicaragua",
    "El Salvador", "St. Vincent and the Grenadines", "Dominican Republic",
    "Honduras", "Bermuda", "Haiti", "Grenada", "Guyana", "Puerto Rico",
    "Belize", "Cuba", "St. Kitts and Nevis", "Anguilla", "Curacao", "Barbados",
    "Suriname", "British Virgin Islands", "Antigua and Barbuda", "Aruba",
    "St. Lucia", "Bahamas", "Cayman Islands", "Dominica", "Montserrat",
    "Sint Maarten", "Bonaire", "French Guiana", "St. Martin",
    "US Virgin Islands", "Guadeloupe", "Turks and Caicos Islands", "Martinique",
    "Curaçao",  # varian cedilla (selain "Curacao")
}
_CAF = {
    "Morocco", "Senegal", "Nigeria", "Tunisia", "Tanzania", "Kenya",
    "Ivory Coast", "Ghana", "Congo DR", "Burkina Faso", "Guinea",
    "South Africa", "Equatorial Guinea", "Cape Verde", "Algeria", "Cameroon",
    "Egypt", "Angola", "Uganda", "Zambia", "Mauritania", "Mozambique", "Mali",
    "Niger", "Sudan", "Zimbabwe", "Burundi", "Lesotho", "Namibia", "Rwanda",
    "Gambia", "Gabon", "Comoros", "Libya", "Guinea-Bissau", "Botswana", "Togo",
    "Madagascar", "Malawi", "Benin", "Central African Republic", "Ethiopia",
    "Liberia", "Chad", "Sierra Leone", "Congo", "Somalia", "Djibouti",
    "Mauritius", "Eritrea", "Eswatini", "Seychelles", "Sao Tome and Principe",
    "South Sudan",
}
_AFC = {
    "Qatar", "Saudi Arabia", "Australia", "Jordan", "South Korea", "Japan",
    "Indonesia", "IR Iran", "Iran", "Oman", "United Arab Emirates", "UAE",
    "Uzbekistan", "Bahrain", "Iraq", "Kuwait", "Hong Kong", "Palestine",
    "China", "China PR", "Kyrgyz Republic", "Thailand", "Lebanon",
    "Bangladesh", "Singapore", "Malaysia", "North Korea", "Tajikistan",
    "Syria", "India", "Myanmar", "Nepal", "Vietnam", "Cambodia", "Sri Lanka",
    "Afghanistan", "Chinese Taipei", "Pakistan", "Yemen", "Philippines",
    "Maldives", "Guam", "Bhutan", "Brunei Darussalam", "Mongolia",
    "Turkmenistan", "Macau", "Northern Mariana Islands", "Timor-Leste", "Laos",
}
_OFC = {
    "New Zealand", "Solomon Islands", "Fiji", "Vanuatu", "Papua New Guinea",
    "New Caledonia", "American Samoa", "Tahiti", "Cook Islands", "Samoa", "Tonga",
}

_CONFEDERATION: dict[str, str] = {}
for _conf_name, _members in (("UEFA", _UEFA), ("CONMEBOL", _CONMEBOL),
                             ("CONCACAF", _CONCACAF), ("CAF", _CAF),
                             ("AFC", _AFC), ("OFC", _OFC)):
    for _t in _members:
        _CONFEDERATION[_t] = _conf_name


def confederation_of(team: str) -> str | None:
    """Konfederasi tim (UEFA/CONMEBOL/CONCACAF/CAF/AFC/OFC) atau None bila
    tak terpetakan (minnow non-FIFA spt Zanzibar → fallback mean global di Fase 2)."""
    if not team:
        return None
    if team in _CONFEDERATION:
        return _CONFEDERATION[team]
    # coba normalisasi alias (USA↔United States, Türkiye↔Turkiye, dll)
    try:
        from backend.scraper.team_alias import _norm
        n = _norm(team)
        for k, v in _CONFEDERATION.items():
            if _norm(k) == n:
                return v
    except Exception:
        pass
    return None


def load_nt_rows(db, cutoff: datetime | None = None) -> list[dict]:
    """Susun pool match NT selesai jadi rows ber-metadata, siap MLE Fase 2.

    cutoff: kalau diberi, HANYA match `match_date < cutoff` (leak-free; aturan
    sama produksi & backtest — cutoff = match_date saat predict).

    Return list of dict:
      home, away, home_goals, away_goals, date, league,
      weight (comp importance), is_neutral (bool),
      home_conf, away_conf (konfederasi atau None)
    """
    from backend.models.database import Match

    q = db.query(Match).filter(
        Match.league.in_(list(_NT_LEAGUES)),
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
        Match.match_date.isnot(None),
    )
    if cutoff is not None:
        q = q.filter(Match.match_date < cutoff)

    rows = []
    for m in q.all():
        rows.append({
            "home": m.home_team, "away": m.away_team,
            "home_goals": int(m.home_score), "away_goals": int(m.away_score),
            "date": m.match_date, "league": m.league,
            "weight": _COMP_WEIGHT_NT.get(m.league, 0.5),
            "is_neutral": m.league in _NEUTRAL_LEAGUES,
            "home_conf": confederation_of(m.home_team),
            "away_conf": confederation_of(m.away_team),
        })
    return rows


def pool_report(db, cutoff: datetime | None = None) -> dict:
    """Diagnostik konektivitas pool (validasi Fase 1) — bukan untuk produksi.

    Cek: total match, tim, jembatan lintas-konfederasi per pasangan, tim unmapped,
    apakah graf konfederasi terhubung penuh (syarat skala identifiable)."""
    from collections import Counter
    from itertools import combinations

    rows = load_nt_rows(db, cutoff)
    teams = {r["home"] for r in rows} | {r["away"] for r in rows}
    unmapped = sorted(t for t in teams if confederation_of(t) is None)

    bridges: Counter = Counter()
    intra = 0
    for r in rows:
        hc, ac = r["home_conf"], r["away_conf"]
        if hc is None or ac is None:
            continue
        if hc == ac:
            intra += 1
        else:
            bridges[tuple(sorted([hc, ac]))] += 1

    confs = {c for r in rows for c in (r["home_conf"], r["away_conf"]) if c}
    all_pairs = set(map(lambda p: tuple(sorted(p)), combinations(confs, 2)))
    missing_pairs = all_pairs - set(bridges.keys())

    return {
        "n_matches": len(rows),
        "n_teams": len(teams),
        "n_unmapped": len(unmapped),
        "unmapped_sample": unmapped[:20],
        "intra_confederation": intra,
        "cross_confederation": sum(bridges.values()),
        "bridges": dict(sorted(bridges.items(), key=lambda x: -x[1])),
        "confederations": sorted(confs),
        "fully_connected": len(missing_pairs) == 0,
        "missing_pairs": sorted(missing_pairs),
    }
