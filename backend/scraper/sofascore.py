"""
Sofascore scraper via curl_cffi (TLS impersonation Chrome124).

Migrasi dari Playwright Firefox — driver rapuh (crash "pipe closed by peer") +
UA lawas `Firefox/120` gampang ke-flag jadi 403. Transport sekarang lewat
`sofascore_http.api_get` (chrome124 impersonation + throttle global lintas-thread
+ abort-on-challenge). SEMUA fungsi publik sinkron (curl_cffi sync).

Perubahan perilaku vs versi Playwright:
- H2H tidak lagi DOM-scraping tab:matches. Pakai endpoint /event/{id}/h2h
  (teamDuel + previousEventHomeTeam/AwayTeam) + /h2h/events, fallback ke
  /team/{id}/events/last/{page}. Hasil identik lewat _parse_h2h.
- Odds langsung via /event/{id}/odds/1/all (curl_cffi lolos anti-bot — tak perlu
  page.evaluate dari dalam browser context).
- Saat IP/traffic ke-flag, api_get raise SofascoreChallengeError → fungsi publik
  hentikan kerja & kembalikan hasil kosong/parsial (jangan terus nembak,
  memperparah & memperpanjang flag).
"""

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.scraper.sofascore_http import (
    api_get,
    make_session,
    SofascoreChallengeError,
)
from backend.core.league_seasons import canonical_season_from_name, current_season

logger = logging.getLogger(__name__)

_WIB = ZoneInfo("Asia/Jakarta")

# Cache daftar event musim agar tidak fetch ulang tiap kali refresh xG.
# TTL 24 jam — cukup panjang untuk daily run tanpa warm-up ulang,
# tapi tetap merefresh daftar event tiap hari.
_SEASON_EVENTS_CACHE_DIR = Path(__file__).resolve().parents[2] / "cache" / "sofascore_season_events"
_SEASON_EVENTS_CACHE_TTL = 24 * 3600


def _season_events_cache_path(tournament_id: int, season_id: int) -> Path:
    return _SEASON_EVENTS_CACHE_DIR / f"{tournament_id}_{season_id}.json"


def get_cached_season_events(tournament_id: int, season_id: int) -> list[dict] | None:
    path = _season_events_cache_path(tournament_id, season_id)
    if not path.exists():
        return None
    if time.time() - path.stat().st_mtime > _SEASON_EVENTS_CACHE_TTL:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def set_cached_season_events(tournament_id: int, season_id: int, events: list[dict]) -> None:
    path = _season_events_cache_path(tournament_id, season_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(events, f)


def _fixture_local_datetime(timestamp: int | float) -> datetime:
    """Convert provider UTC epoch to the DB contract: WIB-naive datetime."""
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone(_WIB).replace(tzinfo=None)

# Sofascore tournament IDs
LEAGUES = {
    # England
    "Premier League":   17,
    "Championship":     18,
    "League One":       24,
    "League Two":       25,
    "FA Cup":           19,
    "Carabao Cup":      21,
    # Spain
    "La Liga":          8,
    "La Liga 2":        54,
    "Copa del Rey":     329,
    # Italy
    "Serie A":          23,
    "Serie B":          53,
    "Coppa Italia":     328,
    # Germany
    "Bundesliga":       35,
    "2. Bundesliga":    44,
    "3. Liga":          491,
    "DFB-Pokal":        217,
    # France
    "Ligue 1":          34,
    "Ligue 2":          182,
    "Coupe de France":  335,
    # Netherlands
    "Eredivisie":           37,
    "Eerste Divisie":       131,
    "KNVB Cup":             330,
    # Portugal
    "Primeira Liga":        238,
    "Liga Portugal 2":      239,
    "Taça de Portugal":     336,
    # Turkey
    "Süper Lig":            52,
    "TFF First League":     98,
    "Turkish Cup":          96,
    # Scotland
    "Scottish Premiership": 36,
    "Scottish Championship":206,
    "Scottish Cup":         347,
    "Scottish League Cup":  332,
    # Belgium
    "Pro League":           38,
    "Challenger Pro League":9,
    "Belgian Cup":          326,
    # Russia
    "Russian Premier League":   203,
    "Russian National League":  204,
    "Russian Cup":              91,
    # Greece
    "Super League":             185,
    "Super League 2":           186,
    "Greek Cup":                375,
    # Austria
    "Austrian Bundesliga":      45,
    "Austrian 2. Liga":         135,
    "ÖFB Cup":                  445,
    # Switzerland
    "Swiss Super League":       215,
    "Swiss Challenge League":   216,
    "Swiss Cup":                399,
    # Croatia
    "HNL":                      170,
    "Croatian 1. NL":           724,
    "Croatian Cup":             307,
    # Hungary
    "Hungarian NB I":           187,
    # Brazil
    "Brasileirão Série A":  325,
    "Brasileirão Série B":  390,
    "Copa do Brasil":       373,
    # Argentina
    "Liga Profesional":     155,
    "Primera Nacional":     703,
    "Copa Argentina":       1024,
    # USA
    "MLS":                  242,
    "USL Championship":     13363,
    "US Open Cup":          495,
    # Mexico
    "Liga MX":              352,
    "Liga de Expansión MX": 697,
    # Japan
    "J1 League":            196,
    "J2 League":            402,
    "Emperor's Cup":        323,
    # South Korea
    "K League 1":           410,
    "K League 2":           777,
    "Korean FA Cup":        615,
    # Saudi Arabia
    "Saudi Pro League":     955,
    "Saudi First Division": 2120,
    "King's Cup":           2058,
    # Scandinavia — Denmark
    "Danish Superliga":     39,
    "Danish 1st Division":  47,
    "Danish Cup":           134,
    # Scandinavia — Sweden
    "Allsvenskan":          40,
    "Superettan":           46,
    "Swedish Cup":          80,
    # Scandinavia — Norway
    "Eliteserien":          20,
    "Norwegian 1st Division": 22,
    "Norwegian Cup":        29,
    # Eastern Europe — Poland
    "Ekstraklasa":          202,
    "I Liga":               229,
    "Polish Cup":           281,
    # Eastern Europe — Czech Republic
    "Fortuna Liga":         172,
    "Czech FNL":            205,
    "Czech Cup":            282,
    # Eastern Europe — Romania
    "Romanian Superliga":   152,
    "Liga II":              562,
    "Romanian Cup":         355,
    # Eastern Europe — Serbia
    "SuperLiga":            210,
    "Serbian First League": 721,
    "Serbian Cup":          314,
    # Middle East — UAE
    "Arabian Gulf League":  971,
    "UAE First Division":   10665,
    "UAE League Cup":       1369,
    # Middle East — Qatar
    "Qatar Stars League":   825,
    "Qatar League 2":       20052,
    "Amir Cup":             22412,
    # Middle East — Iran
    "Persian Gulf Pro League": 915,
    "Azadegan League":      11338,
    "Hazfi Cup":            11497,
    # Middle East — Israel
    "Israeli Premier League":   266,
    # China
    "Chinese Super League": 649,
    "China League One":     782,
    "China League Two":     10381,
    "Chinese FA Cup":       882,
    # Australia
    "A-League Men":         136,
    "Australia Cup":        1786,
    # India
    "ISL":                  1900,
    "I-League":             848,
    # Thailand
    "Thai League 1":        1032,
    "Thai League 2":        10511,
    "Thai League 3":        24333,
    "Thai League Cup":      23798,
    # Malaysia & Singapore
    "Malaysian Super League":     1000,
    "Singaporean Premier League": 634,
    # South America — Colombia
    "Liga BetPlay":         11539,
    "Colombian Primera B":  1238,
    "Copa Colombia":        1335,
    # South America — Chile
    "Chilean Primera División": 11653,
    "Chilean Primera B":    1240,
    "Copa Chile":           1221,
    # South America — Uruguay
    "Uruguayan Primera":    278,
    "Uruguayan Segunda":    1908,
    "Copa Uruguay":         18877,
    # South America — Peru
    "Liga 1 Peru":          406,
    "Liga 2 Peru":          10297,
    # South America — Venezuela, Ecuador, Bolivia, Paraguay
    "Venezuelan Primera División":  231,
    "LigaPro Ecuador":              240,
    "Bolivian Liga Profesional":    16368,
    # FIX 2026-07-29: dulu 385 → `/unique-tournament/385/seasons` 404 (ID salah/usang),
    # sehingga `sofascore_team_stats` gagal "Tidak dapat seasons" dan liga ini TAK PERNAH
    # punya baris TeamStats — akibatnya λ jatuh ke placeholder 1.3/1.3 di 106 prediksi.
    # ID benar diambil dari event riil: /event/15227366 → uniqueTournament.id = 11541
    # ("Primera División", 17 musim, terkini 2026 / season 87238). Liga ini berformat
    # Apertura/Clausura — fase-nya muncul sebagai season, bukan tournament terpisah.
    "Paraguayan Primera División":  11541,
    # Africa — Egypt
    "Egyptian Premier League": 808,
    "Egypt Cup":            2305,
    # Africa — Morocco
    "Botola Pro":           937,
    "Botola Pro 2":         10554,
    "Throne Cup":           1434,
    # Indonesia
    "Liga 1":           1015,
    "Liga 2":           23229,
    # CONCACAF
    "Concacaf Champions Cup":   1282,
    "Concacaf League":          683,
    # AFC
    "AFC Champions League Elite": 2076,
    # CONMEBOL
    "CONMEBOL Libertadores":    384,
    "CONMEBOL Sudamericana":    480,
    # UEFA Club Competitions
    "Champions League": 7,
    "Europa League":    679,
    "Conference League":17015,
}
REVERSE_LEAGUES = {v: k for k, v in LEAGUES.items()}


# ─── HTTP helpers (curl_cffi) ──────────────────────────────────────────────────

def _get_season_id(session, tournament_id: int) -> int | None:
    """Ambil season ID terbaru untuk satu liga dari Sofascore."""
    data = api_get(session, f"/unique-tournament/{tournament_id}/seasons")
    if data and data.get("seasons"):
        return data["seasons"][0]["id"]
    return None


def _fuzzy(a: str, b: str) -> float:
    a, b = a.lower().strip(), b.lower().strip()
    ratio = SequenceMatcher(None, a, b).ratio()
    # Bonus jika salah satu mengandung yang lain sebagai substring
    if a in b or b in a:
        ratio = max(ratio, 0.85)
    return ratio


def _match_score(home_team: str, away_team: str, event: dict) -> float:
    h = event.get("homeTeam", {}).get("name", "")
    a = event.get("awayTeam", {}).get("name", "")
    # Coba kedua urutan (ESPN dan Sofascore kadang beda home/away)
    normal  = (_fuzzy(home_team, h) + _fuzzy(away_team, a)) / 2
    swapped = (_fuzzy(away_team, h) + _fuzzy(home_team, a)) / 2
    return max(normal, swapped)


def _verify_event_id(session, event_id, home_team: str, away_team: str) -> dict | None:
    """Kembalikan event obj bila `event_id` BENAR milik pertandingan ini.

    Dipakai untuk memanfaatkan id yang SUDAH tersimpan di `Match.sofascore_id`
    alih-alih menemukannya ulang lewat pencocokan nama. Kolom itu menyimpan
    CAMPURAN id ESPN dan Sofascore (penamaannya legacy), jadi id-nya harus
    dibuktikan — dan pembuktiannya lewat DATA, bukan lewat menebak panjang digit
    atau daftar liga yang harus diingat manusia (antipattern yang sudah berulang
    kali jadi bug di repo ini).

    Terverifikasi 2026-08-05: id Sofascore 16171176 → skor 1.0; id ESPN
    401862754 → endpoint mengembalikan NIHIL. Jadi satu jalur kode menangani
    kedua keluarga id tanpa perlu tahu asalnya.
    """
    if not event_id:
        return None
    try:
        data = api_get(session, f"/event/{event_id}")
    except SofascoreChallengeError:
        raise
    except Exception:
        return None
    event = (data or {}).get("event") or {}
    if not event:
        return None
    if _match_score(home_team, away_team, event) < 0.65:
        logger.info(
            f"[Sofascore] id tersimpan {event_id} BUKAN milik {home_team} vs {away_team} "
            f"(event: {event.get('homeTeam', {}).get('name')} vs "
            f"{event.get('awayTeam', {}).get('name')}) → jatuh ke pencarian nama"
        )
        return None
    return event


def _resolve_event_id(
    session,
    home_team: str,
    away_team: str,
    match_date: datetime | None,
    sched_cache: dict | None = None,
    known_event_id=None,
) -> tuple[int | None, dict | None]:
    """Cari Sofascore event ID + event obj berdasarkan nama tim + tanggal.
    Coba tanggal utama, lalu H-1 / H+1 (timezone offset ESPN vs Sofascore).
    sched_cache: optional {date_str: [events]} untuk hindari re-fetch antar match.
    known_event_id: id yang sudah tersimpan (mis. `Match.sofascore_id`). Dicoba
        DULU dan dipakai hanya bila terbukti milik pertandingan ini — pencocokan
        eksak mengalahkan pencocokan nama yang bisa memilih event yang salah.
    """
    verified = _verify_event_id(session, known_event_id, home_team, away_team)
    if verified is not None:
        return int(known_event_id), verified

    base_dt = match_date or datetime.utcnow()
    dates_to_try = [base_dt]
    if match_date:
        dates_to_try += [base_dt - timedelta(days=1), base_dt + timedelta(days=1)]

    best_score, best_id, best_event, best_date = 0.0, None, None, None
    for dt in dates_to_try:
        ds = dt.strftime("%Y-%m-%d")
        if sched_cache is not None and ds in sched_cache:
            events = sched_cache[ds]
        else:
            data = api_get(session, f"/sport/football/scheduled-events/{ds}")
            events = (data or {}).get("events", [])
            if sched_cache is not None:
                sched_cache[ds] = events
        if not events:
            logger.warning(f"[Sofascore] Tidak ada scheduled events untuk {ds}")
            continue

        candidates = []
        for event in events:
            score = _match_score(home_team, away_team, event)
            h = event.get("homeTeam", {}).get("name", "")
            a = event.get("awayTeam", {}).get("name", "")
            candidates.append((score, h, a))
            if score > best_score:
                best_score, best_id, best_event, best_date = score, event.get("id"), event, ds

        top3 = sorted(candidates, reverse=True)[:3]
        logger.info(f"[Sofascore] Top 3 kandidat {ds}: {[(f'{s:.2f}', h, a) for s, h, a in top3]}")
        if best_score >= 0.65:
            break

    if best_score >= 0.65 and best_id:
        logger.info(
            f"[Sofascore] Match ditemukan (score={best_score:.2f}, date={best_date}): "
            f"event_id={best_id}"
        )
        return best_id, best_event

    # ── Fallback: team-search → team events (2026-07: endpoint
    # /sport/football/scheduled-events/{date} DIHAPUS Sofascore — 404 JSON resmi
    # di semua tanggal/host/versi, bukan flag; endpoint lain tetap 200).
    # Jalur pengganti: /search/all?q={team} → /team/{id}/events/next|last/0,
    # skor kandidat dgn _match_score + window tanggal ±2 hari.
    eid, ev = _resolve_event_id_via_team_search(session, home_team, away_team, match_date)
    if eid:
        return eid, ev

    logger.warning(
        f"[Sofascore] Match tidak ditemukan untuk {home_team} vs {away_team} "
        f"(best_score={best_score:.2f})"
    )
    return None, None


def _resolve_event_id_via_team_search(
    session,
    home_team: str,
    away_team: str,
    match_date: datetime | None,
) -> tuple[int | None, dict | None]:
    """Cari event via search tim (pengganti scheduled-events yang di-retire)."""
    from urllib.parse import quote

    # Token generik klub — search Sofascore MENOLAK nama panjang lengkap
    # (q="Central Español Fútbol Club" → 0 hasil; q="Central Español" → id 3232).
    _GENERIC = ("futbol club", "fútbol club", "football club", "club atletico",
                "club atlético", "clube", " fc", "fc ", " cf", "cf ", " ca ",
                " sc", "sc ", " ac", "ac ", " cd", "cd ", " afc", " sad")

    def _query_variants(name: str) -> list[str]:
        out = [name]
        low = name.lower()
        stripped = low
        for tok in _GENERIC:
            stripped = stripped.replace(tok, " ")
        stripped = " ".join(stripped.split())
        if stripped and stripped != low:
            out.append(stripped)
        words = name.split()
        if len(words) > 2:
            out.append(" ".join(words[:2]))
        seen, uniq = set(), []
        for q in out:
            k = q.lower()
            if k and k not in seen:
                seen.add(k)
                uniq.append(q)
        return uniq

    def _team_ids(query: str) -> list[int]:
        """Kandidat tim; gate pakai _fuzzy (substring-aware) — SequenceMatcher
        mentah menolak nama pendek vs panjang ("Juventud" vs "Juventud de Las
        Piedras" = 0.53) sekaligus meloloskan klub beda negara ("Juventude").
        Ambil ≤3 kandidat; _match_score (home+away) yang memutuskan."""
        ids: list[int] = []
        for q in _query_variants(query):
            try:
                d = api_get(session, f"/search/all?q={quote(q)}")
            except SofascoreChallengeError:
                raise
            except Exception:
                continue
            scored = []
            for r in (d or {}).get("results", []):
                if r.get("type") != "team":
                    continue
                ent = r.get("entity", {})
                name = ent.get("name", "")
                tid = ent.get("id")
                # buang tim reserve/junior — sering muncul & bikin false match
                if tid and not any(k in name.lower() for k in ("reserve", "u19", "u20", "u21", "u23")):
                    sc = _fuzzy(query, name)
                    if sc >= 0.6:
                        scored.append((sc, tid))
            for _, tid in sorted(scored, reverse=True):
                if tid not in ids:
                    ids.append(tid)
            if ids:
                break   # varian query ini sudah menghasilkan kandidat
        return ids[:3]

    best_score, best_id, best_event = 0.0, None, None
    for query in (home_team, away_team):
        for tid in _team_ids(query):
            for bucket in ("next", "last"):
                try:
                    d = api_get(session, f"/team/{tid}/events/{bucket}/0")
                except SofascoreChallengeError:
                    raise
                except Exception:
                    continue
                for event in (d or {}).get("events", []):
                    if match_date and event.get("startTimestamp"):
                        ev_dt = datetime.utcfromtimestamp(event["startTimestamp"])
                        if abs((ev_dt - match_date).total_seconds()) > 2 * 86400:
                            continue
                    score = _match_score(home_team, away_team, event)
                    if score > best_score:
                        best_score, best_id, best_event = score, event.get("id"), event
        if best_score >= 0.65:
            break

    if best_score >= 0.65 and best_id:
        logger.info(
            f"[Sofascore] Match ditemukan via team-search (score={best_score:.2f}): "
            f"event_id={best_id}"
        )
        return best_id, best_event
    return None, None


def _is_swapped(home_team: str, away_team: str, ev: dict) -> bool:
    """True bila home/away event Sofascore TERBALIK vs match kita (audit #5 —
    fuzzy matcher menerima orientasi kebalik via max(normal, swapped), tapi
    lineup/statistik/H2H/incidents dulu disimpan apa adanya → ketuker)."""
    sh = (ev.get("homeTeam") or {}).get("name") or ""
    sa = (ev.get("awayTeam") or {}).get("name") or ""
    if not sh or not sa:
        return False
    normal = _fuzzy(home_team, sh) + _fuzzy(away_team, sa)
    swapped = _fuzzy(home_team, sa) + _fuzzy(away_team, sh)
    return swapped > normal + 0.1


def _flip_lineups(lineups: dict) -> dict:
    out = dict(lineups)
    out["home"], out["away"] = lineups.get("away", {}), lineups.get("home", {})
    return out


def _flip_statistics(stats: dict) -> dict:
    out = {}
    for k, v in stats.items():
        if k.startswith("home_"):
            out["away_" + k[5:]] = v
        elif k.startswith("away_"):
            out["home_" + k[5:]] = v
        else:
            out[k] = v
    return out


def _flip_h2h(h2h: dict) -> dict:
    """teamDuel & form relatif terhadap home event → tukar. Entri events berisi
    nama tim absolut per pertandingan historis → TIDAK diubah."""
    out = dict(h2h)
    out["home_wins"], out["away_wins"] = h2h.get("away_wins", 0), h2h.get("home_wins", 0)
    out["home_form"], out["away_form"] = h2h.get("away_form", []), h2h.get("home_form", [])
    return out


def _flip_incidents(inc: dict) -> dict:
    def _fl(items):
        return [{**i, "team": ("away" if i.get("team") == "home" else "home")} for i in items]
    return {"goals": _fl(inc.get("goals", [])), "red_cards": _fl(inc.get("red_cards", []))}


def _fetch_h2h(session, event_id: int, home_team_id: int | None, away_team_id: int | None) -> dict:
    """H2H via API: /h2h (teamDuel + prev form) + /h2h/events (meetings),
    fallback /team/{id}/events/last bila kurang lengkap. Return _parse_h2h(...)."""
    h2h_agg    = api_get(session, f"/event/{event_id}/h2h")
    h2h_events = api_get(session, f"/event/{event_id}/h2h/events")

    has_events = bool(h2h_events and h2h_events.get("events"))
    has_form   = bool(h2h_agg and (h2h_agg.get("previousEventHomeTeam") or h2h_agg.get("previousEventAwayTeam")))

    if (not has_events or not has_form) and home_team_id and away_team_id:
        logger.info(
            f"[Sofascore] /h2h kurang lengkap → fallback team events "
            f"(home={home_team_id}, away={away_team_id})"
        )
        home_evs = (api_get(session, f"/team/{home_team_id}/events/last/0") or {}).get("events", [])
        away_evs = (api_get(session, f"/team/{away_team_id}/events/last/0") or {}).get("events", [])
        if not has_events:
            meetings = [
                ev for ev in home_evs
                if away_team_id in (
                    ev.get("homeTeam", {}).get("id"),
                    ev.get("awayTeam", {}).get("id"),
                )
            ][:5]
            h2h_events = {"events": meetings}
            logger.info(f"[Sofascore] Built {len(meetings)} H2H meetings dari team events")
        if not has_form:
            if h2h_agg is None:
                h2h_agg = {}
            h2h_agg["previousEventHomeTeam"] = home_evs[:5]
            h2h_agg["previousEventAwayTeam"] = away_evs[:5]

    return _parse_h2h(h2h_agg or {}, h2h_events or {})


def _fetch_odds(session, event_id: int) -> list[dict]:
    """Fetch + parse odds market via /event/{id}/odds/1/all (provider 1 = bet365)."""
    data = api_get(session, f"/event/{event_id}/odds/1/all")
    if not data:
        logger.warning(f"[Sofascore] Odds kosong untuk event {event_id}")
        return []
    from backend.scraper.sofascore_odds import _parse_markets
    markets = _parse_markets(data, event_id)
    logger.info(f"[Sofascore] Odds fetched: {len(markets)} markets")
    return markets


def _enrich_missing_players(session, lineups: dict, tournament_id: int, season_id: int) -> dict:
    """Enrich tiap missing player dengan stats musim ini: goals, assists, rating, apps."""
    for side in ("home", "away"):
        for player in lineups.get(side, {}).get("missing", []):
            pid = player.get("player_id")
            if not pid:
                continue
            data = api_get(
                session,
                f"/player/{pid}/unique-tournament/{tournament_id}/season/{season_id}/statistics/overall",
            )
            if not data:
                continue
            s = data.get("statistics", {})
            if s.get("goals") is not None:
                player["goals"] = s["goals"]
            if s.get("goalAssist") is not None:
                player["assists"] = s["goalAssist"]
            if s.get("rating") is not None:
                try:
                    player["rating"] = round(float(s["rating"]), 1)
                except (TypeError, ValueError):
                    pass
            appearances = s.get("appearances") or s.get("matchesPlayed")
            if appearances is not None:
                player["appearances"] = appearances
            logger.info(
                f"[Sofascore] PlayerStats: {player['name']} → "
                f"G:{player.get('goals')} A:{player.get('assists')} "
                f"★{player.get('rating')} ({player.get('appearances')}ap)"
            )
    return lineups


# ─── Event ID Finder ──────────────────────────────────────────────────────────

def find_event_id(home_team: str, away_team: str, match_date: datetime) -> int | None:
    """Cari Sofascore event ID berdasarkan nama tim + tanggal."""
    try:
        with make_session() as session:
            eid, _ = _resolve_event_id(session, home_team, away_team, match_date)
            return eid
    except SofascoreChallengeError as e:
        logger.warning(f"[Sofascore] {e}")
        return None


# ─── Combined: find event ID + scrape (satu session) ──────────────────────────

def find_and_scrape(
    home_team: str,
    away_team: str,
    match_date: datetime,
    known_event_id: int | None = None,
    tournament_id: int | None = None,
) -> tuple[int | None, dict]:
    """Cari event ID + scrape lineup, statistics, H2H, incidents, odds dalam satu
    session curl_cffi. Jika tournament_id ada, missing players di-enrich dengan
    season stats. Return (event_id, data) — (None, {}) bila gagal / ke-flag."""
    try:
        with make_session() as session:
            event_id = known_event_id
            best_event = None
            found_tid = tournament_id

            if not event_id:
                event_id, best_event = _resolve_event_id(session, home_team, away_team, match_date)
            if not event_id:
                return None, {}

            # Event detail → team IDs + tournament_id (kalau best_event belum ada)
            ev_detail = api_get(session, f"/event/{event_id}")
            ev_obj = (ev_detail or {}).get("event") or {}
            if not best_event:
                best_event = ev_obj or None
            home_team_id = (best_event or {}).get("homeTeam", {}).get("id")
            away_team_id = (best_event or {}).get("awayTeam", {}).get("id")
            if not found_tid and best_event:
                found_tid = (
                    best_event.get("tournament", {})
                    .get("uniqueTournament", {})
                    .get("id")
                )

            # API calls (sekuensial; throttle global yang mengatur pacing)
            lineups_raw   = api_get(session, f"/event/{event_id}/lineups")
            stats_raw     = api_get(session, f"/event/{event_id}/statistics")
            incidents_raw = api_get(session, f"/event/{event_id}/incidents")

            h2h          = _fetch_h2h(session, event_id, home_team_id, away_team_id)
            odds_markets = _fetch_odds(session, event_id)

            lineups_parsed = _parse_lineups(lineups_raw or {})

            # Enrich missing players dengan season stats
            if found_tid:
                try:
                    season_id = _get_season_id(session, found_tid)
                    if season_id:
                        total_missing = sum(
                            len(lineups_parsed.get(s, {}).get("missing", []))
                            for s in ("home", "away")
                        )
                        logger.info(
                            f"[Sofascore] Enriching {total_missing} missing players "
                            f"(tournament={found_tid}, season={season_id})"
                        )
                        lineups_parsed = _enrich_missing_players(
                            session, lineups_parsed, found_tid, season_id
                        )
                except SofascoreChallengeError:
                    raise
                except Exception as e:
                    logger.warning(f"[Sofascore] enrichment gagal (non-critical): {e}")

    except SofascoreChallengeError as e:
        logger.warning(f"[Sofascore] {e} — hentikan scrape match ini")
        return None, {}

    statistics = _parse_statistics(stats_raw or {})
    incidents = _parse_incidents(incidents_raw or {})

    # Audit #5: orientasi event terbalik → flip SEMUA artefak side-dependent
    # sebelum return, jadi caller (routes) tak perlu tahu apa-apa.
    if best_event and _is_swapped(home_team, away_team, best_event):
        logger.warning(
            f"[Sofascore] Orientasi event TERBALIK vs match ({home_team} vs {away_team}) "
            f"→ lineup/statistik/H2H/incidents/odds di-flip"
        )
        lineups_parsed = _flip_lineups(lineups_parsed)
        statistics = _flip_statistics(statistics)
        h2h = _flip_h2h(h2h)
        incidents = _flip_incidents(incidents)
        if odds_markets:
            from backend.services.odds_service import _flip_market_orientation
            odds_markets = _flip_market_orientation(odds_markets)

    return event_id, {
        "lineups":    lineups_parsed,
        "statistics": statistics,
        "h2h":        h2h,
        "incidents":  incidents,
        "odds":       odds_markets,
    }


# ─── Batch match statistics discovery ────────────────────────────────────────

def batch_fetch_match_stats(
    matches: list[dict],
    delay_between: float = 4.0,
    *,
    raise_on_challenge: bool = False,
) -> list[dict]:
    """Scrape match statistics + xG untuk banyak match (satu session).

    matches: list of {match_id, home_team, away_team, match_date (datetime)}
    scheduled-events di-cache per tanggal. Abort (return parsial) saat ke-flag,
    kecuali ``raise_on_challenge=True`` agar lifecycle job dapat menandai abort.
    `delay_between` di-keep untuk kompatibilitas signature; pacing diatur throttle.
    """
    from collections import defaultdict

    results: list[dict] = []
    sched_cache: dict[str, list] = {}
    # Tri-state per RUN: apakah id tersimpan liga ini berguna?
    #   None = belum tahu | True = pakai terus | False = berhenti mencoba
    # Satu panggilan terbuang per run untuk liga ber-id ESPN, bukan per match —
    # dan tanpa daftar liga yang harus dirawat manusia.
    known_id_useful: bool | None = None

    by_date: dict[str, list] = defaultdict(list)
    for m in matches:
        by_date[m["match_date"].strftime("%Y-%m-%d")].append(m)

    logger.info(f"[BatchStats] {len(matches)} matches → {len(by_date)} tanggal")

    try:
        with make_session() as session:
            for date_str, day_matches in sorted(by_date.items()):
                for m in day_matches:
                    mid = m["match_id"]
                    known = m.get("known_event_id") if known_id_useful is not False else None
                    event_id, _ev = _resolve_event_id(
                        session, m["home_team"], m["away_team"], m["match_date"],
                        sched_cache=sched_cache, known_event_id=known,
                    )
                    if known:
                        hit = str(event_id) == str(known)
                        if known_id_useful is None:
                            known_id_useful = hit
                            logger.info(
                                f"[BatchStats] id tersimpan {'TERPAKAI' if hit else 'tak cocok'} "
                                f"→ {'dipakai' if hit else 'dilewati'} untuk sisa run ini"
                            )
                    if not event_id:
                        logger.warning(
                            f"[BatchStats] event_id tidak ditemukan match_id={mid} "
                            f"({m['home_team']} vs {m['away_team']})"
                        )
                        # `fetched=False` → pemanggil TIDAK boleh menulis baris
                        # penanda. Kegagalan resolusi itu sementara/bisa
                        # diperbaiki; menandainya "sudah dicoba" mengunci match
                        # ini dari batch berikutnya SELAMANYA.
                        results.append({"match_id": mid, "event_id": None, "fetched": False,
                                        "home_xg": None, "away_xg": None})
                        continue

                    logger.info(f"[BatchStats] match_id={mid} → event_id={event_id}")
                    stat_data = api_get(session, f"/event/{event_id}/statistics")
                    if not stat_data:
                        # Sama seperti di atas: tak ada respons ≠ "liga ini tak
                        # punya statistik". Biarkan bisa dicoba lagi.
                        results.append({"match_id": mid, "event_id": event_id, "fetched": False,
                                        "home_xg": None, "away_xg": None})
                        continue
                    parsed = _parse_statistics(stat_data)
                    # Audit #5: orientasi terbalik → flip stats (xG home/away ketuker
                    # akan meracuni agregat venue-xG TeamStats)
                    if _ev and _is_swapped(m["home_team"], m["away_team"], _ev):
                        logger.warning(f"[BatchStats] match_id={mid}: orientasi TERBALIK → stats di-flip")
                        parsed = _flip_statistics(parsed)
                    results.append({
                        "match_id": mid,
                        "event_id": event_id,
                        # Respons statistik BENAR-BENAR diterima. Boleh ditandai
                        # "sudah dicoba" walau isinya tanpa xG — itu memang
                        # jawaban hulu (mis. Arabian Gulf: 121 item statistik,
                        # `Expected goals` tidak termasuk), bukan kegagalan.
                        "fetched":  True,
                        "home_xg":  parsed.get("home_xg"),
                        "away_xg":  parsed.get("away_xg"),
                        "stats":    parsed,
                    })
    except SofascoreChallengeError as e:
        logger.warning(f"[BatchStats] {e} — abort batch, kembalikan {len(results)} hasil parsial")
        if raise_on_challenge:
            raise

    return results


def batch_fetch_match_stats_for_season(
    tournament_id: int,
    season_id: int,
    matches: list[dict],
    *,
    events: list[dict] | None = None,
    raise_on_challenge: bool = False,
) -> list[dict]:
    """Fetch xG for DB matches using the exact historical season event list.

    The normal batch helper resolves IDs through ``scheduled-events/{date}``,
    which is not reliable for old seasons.  Historical backfills must walk the
    season-scoped ``events/last`` pages instead, then match by team/date.

    ``events`` can be passed to skip the tournament event-list fetch (useful
    when the list has been cached).
    """
    from collections import defaultdict
    from datetime import timedelta

    def _norm(value: str) -> str:
        return " ".join((value or "").casefold().replace("-", " ").split())

    def _score(match: dict, event: dict) -> float:
        home = event.get("homeTeam", {}).get("name", "")
        away = event.get("awayTeam", {}).get("name", "")
        normal = (_fuzzy(match["home_team"], home) + _fuzzy(match["away_team"], away)) / 2
        swapped = (_fuzzy(match["away_team"], home) + _fuzzy(match["home_team"], away)) / 2
        return max(normal, swapped)

    results: list[dict] = []
    try:
        with make_session() as session:
            if events is None:
                events: list[dict] = []
                page = 0
                while True:
                    data = api_get(
                        session,
                        f"/unique-tournament/{int(tournament_id)}/season/{int(season_id)}/events/last/{page}",
                    ) or {}
                    batch = data.get("events", [])
                    if not batch:
                        break
                    events.extend(batch)
                    if not data.get("hasNextPage", False):
                        break
                    page += 1

            by_date: dict[str, list[dict]] = defaultdict(list)
            for event in events:
                ts = event.get("startTimestamp")
                if ts:
                    by_date[datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d")].append(event)

            used: set[int] = set()
            for match in matches:
                date = match.get("match_date")
                candidates: list[dict] = []
                for delta in (-1, 0, 1):
                    key = (date + timedelta(days=delta)).strftime("%Y-%m-%d")
                    candidates.extend(by_date.get(key, []))
                ranked = sorted(
                    ((event, _score(match, event)) for event in candidates if event.get("id") not in used),
                    key=lambda pair: pair[1],
                    reverse=True,
                )
                best = ranked[0][0] if ranked and ranked[0][1] >= 0.78 else None
                if not best:
                    results.append({
                        "match_id": match["match_id"],
                        "event_id": None,
                        "fetched": False,
                        "home_xg": None,
                        "away_xg": None,
                    })
                    continue
                event_id = int(best["id"])
                used.add(event_id)
                stat_data = api_get(session, f"/event/{event_id}/statistics")
                if not stat_data:
                    results.append({
                        "match_id": match["match_id"],
                        "event_id": event_id,
                        "fetched": False,
                        "home_xg": None,
                        "away_xg": None,
                    })
                    continue
                parsed = _parse_statistics(stat_data)
                if _is_swapped(match["home_team"], match["away_team"], best):
                    parsed = _flip_statistics(parsed)
                results.append({
                    "match_id": match["match_id"],
                    "event_id": event_id,
                    "fetched": True,
                    "home_xg": parsed.get("home_xg"),
                    "away_xg": parsed.get("away_xg"),
                    "stats": parsed,
                })
    except SofascoreChallengeError:
        if raise_on_challenge:
            raise
    return results


def fetch_season_events(
    tournament_id: int,
    season_id: int,
    *,
    raise_on_challenge: bool = False,
) -> list[dict]:
    """Return every finished event from one exact SofaScore season.

    Historical imports must never use the calendar ``scheduled-events`` feed:
    old dates can be incomplete and, worse, can resolve a similarly named
    competition.  This endpoint is explicitly scoped by both tournament and
    season.  A provider challenge aborts the caller when requested, so a batch
    remains resumable rather than continuing to hammer the API.
    """
    events: list[dict] = []
    try:
        with make_session() as session:
            page = 0
            while True:
                data = api_get(
                    session,
                    f"/unique-tournament/{int(tournament_id)}/season/{int(season_id)}/events/last/{page}",
                ) or {}
                batch = data.get("events", [])
                if not batch:
                    break
                events.extend(
                    event for event in batch
                    if event.get("status", {}).get("type") == "finished"
                )
                if not data.get("hasNextPage", False):
                    break
                page += 1
    except SofascoreChallengeError:
        if raise_on_challenge:
            raise
    return events


# ─── League Fixtures Scraper ──────────────────────────────────────────────────

_STATUS_MAP = {
    "notstarted": "scheduled",
    "inprogress":  "live",
    "finished":    "finished",
    "postponed":   "postponed",
    "canceled":    "cancelled",
    "cancelled":   "cancelled",
}


def _parse_event_fixture(event: dict, league_name: str) -> dict | None:
    """Parse satu event Sofascore menjadi dict fixture standar."""
    try:
        ts = event.get("startTimestamp")
        if not ts:
            return None
        match_date = _fixture_local_datetime(ts)
        raw_status = event.get("status", {}).get("type", "notstarted")
        status = _STATUS_MAP.get(raw_status, "scheduled")
        home_score = event.get("homeScore", {}).get("current")
        away_score = event.get("awayScore", {}).get("current")
        tid = event.get("tournament", {}).get("uniqueTournament", {}).get("id")
        provider_season = event.get("season") or {}
        season_label = str(
            provider_season.get("name")
            or provider_season.get("year")
            or ""
        )
        season = (
            canonical_season_from_name(league_name, season_label)
            or current_season(league_name)
        )
        round_info = event.get("roundInfo") or {}
        venue = event.get("venue") or {}
        city = venue.get("city") or {} if isinstance(venue, dict) else {}
        return {
            "sofascore_id": event["id"],
            "provider":     "sofascore",
            "home_team":    event["homeTeam"]["name"],
            "away_team":    event["awayTeam"]["name"],
            "match_date":   match_date,
            "league":       league_name,
            "league_id":    str(tid) if tid else "",
            "season":       season,
            "status":       status,
            "home_score":   home_score,
            "away_score":   away_score,
            "competition_context": {
                "source": "sofascore_fixture",
                "provider_match_id": str(event["id"]),
                "stage_name": (
                    (event.get("stage") or {}).get("name")
                    if isinstance(event.get("stage"), dict) else event.get("stage")
                ),
                "stage_id": (
                    (event.get("stage") or {}).get("id")
                    if isinstance(event.get("stage"), dict) else None
                ),
                "round_name": round_info.get("name"),
                "round_number": round_info.get("round"),
                "matchday_number": round_info.get("round"),
                "leg_number": (
                    event.get("cupMatchInRound") or round_info.get("leg")
                    or (2 if event.get("previousLegEventId") else None)
                ),
                "provider_tie_id": event.get("tieId") or event.get("seriesId"),
                "previous_leg_event_id": event.get("previousLegEventId"),
                "twoLegged": event.get("twoLegged"),
                "neutral_site": (
                    event.get("neutralGround")
                    if isinstance(event.get("neutralGround"), bool) else None
                ),
                "venue_name": venue.get("name") if isinstance(venue, dict) else None,
                "venue_city": city.get("name") if isinstance(city, dict) else None,
                "venue_country": (
                    (venue.get("country") or {}).get("name")
                    if isinstance(venue, dict) else None
                ),
            },
        }
    except (KeyError, TypeError) as e:
        logger.warning(f"[Sofascore] Gagal parse event: {e} — {event.get('id')}")
        return None


def scrape_league_fixtures(
    league_name: str,
    days_ahead: int = 14,
    days_back: int = 60,
) -> list[dict]:
    """Ambil upcoming fixtures + past results untuk satu liga dari Sofascore."""
    tid = LEAGUES.get(league_name)
    if not tid:
        logger.error(f"[Sofascore] League '{league_name}' tidak ditemukan di LEAGUES")
        return []

    now_wib = datetime.now(_WIB).replace(tzinfo=None)
    cutoff_future = now_wib + timedelta(days=days_ahead)
    cutoff_past   = now_wib - timedelta(days=days_back)
    results: list[dict] = []

    try:
        with make_session() as session:
            sid = _get_season_id(session, tid)
            if not sid:
                logger.error(f"[Sofascore] Gagal get season ID untuk {league_name} (tid={tid})")
                return []
            logger.info(f"[Sofascore] {league_name}: tid={tid}, sid={sid}")

            # Upcoming events (next pages)
            page_idx = 0
            while True:
                data = api_get(session, f"/unique-tournament/{tid}/season/{sid}/events/next/{page_idx}")
                if not data:
                    break
                events = data.get("events", [])
                if not events:
                    break
                for ev in events:
                    f = _parse_event_fixture(ev, league_name)
                    if f and f["match_date"] <= cutoff_future:
                        results.append(f)
                last_ts = events[-1].get("startTimestamp", 0)
                last_dt = _fixture_local_datetime(last_ts) if last_ts else now_wib
                if last_dt > cutoff_future or not data.get("hasNextPage", False):
                    break
                page_idx += 1

            # Past results (last pages)
            page_idx = 0
            while True:
                data = api_get(session, f"/unique-tournament/{tid}/season/{sid}/events/last/{page_idx}")
                if not data:
                    break
                events = data.get("events", [])
                if not events:
                    break
                for ev in events:
                    f = _parse_event_fixture(ev, league_name)
                    if f and f["match_date"] >= cutoff_past:
                        results.append(f)
                last_ts = events[-1].get("startTimestamp", 0)
                last_dt = _fixture_local_datetime(last_ts) if last_ts else now_wib
                if last_dt < cutoff_past or not data.get("hasNextPage", False):
                    break
                page_idx += 1
    except SofascoreChallengeError as e:
        logger.warning(f"[Sofascore] {e} — kembalikan {len(results)} fixtures parsial")

    logger.info(f"[Sofascore] {league_name}: {len(results)} fixtures ditemukan")
    return results


# ─── Match Data Scraper ────────────────────────────────────────────────────────

def scrape_match_data(event_id: int) -> dict:
    """Scrape lineups, statistics, H2H, incidents dari Sofascore (satu session)."""
    try:
        with make_session() as session:
            lineups_raw   = api_get(session, f"/event/{event_id}/lineups")
            stats_raw     = api_get(session, f"/event/{event_id}/statistics")
            incidents_raw = api_get(session, f"/event/{event_id}/incidents")

            ev_raw = api_get(session, f"/event/{event_id}")
            ev_obj = (ev_raw or {}).get("event", {}) or {}
            home_team_id = ev_obj.get("homeTeam", {}).get("id")
            away_team_id = ev_obj.get("awayTeam", {}).get("id")
            h2h = _fetch_h2h(session, event_id, home_team_id, away_team_id)
    except SofascoreChallengeError as e:
        logger.warning(f"[Sofascore] {e}")
        return {"lineups": {}, "statistics": {}, "h2h": {}, "incidents": {}}

    return {
        "lineups":    _parse_lineups(lineups_raw or {}),
        "statistics": _parse_statistics(stats_raw or {}),
        "h2h":        h2h,
        "incidents":  _parse_incidents(incidents_raw or {}),
    }


def scrape_h2h(event_id: int, home_team: str | None = None, away_team: str | None = None) -> dict:
    """Scrape H2H (record + meetings + form) via API.

    home_team/away_team (opsional): nama tim versi Match kita — bila diberikan dan
    orientasi event ternyata terbalik, record/form di-flip (audit #5).
    """
    try:
        with make_session() as session:
            ev_raw = api_get(session, f"/event/{event_id}")
            ev_obj = (ev_raw or {}).get("event") or {}
            home_team_id = ev_obj.get("homeTeam", {}).get("id")
            away_team_id = ev_obj.get("awayTeam", {}).get("id")
            logger.info(
                f"[Sofascore H2H] event={event_id} home={home_team_id} away={away_team_id}"
            )
            h2h = _fetch_h2h(session, event_id, home_team_id, away_team_id)
            if home_team and away_team and _is_swapped(home_team, away_team, ev_obj):
                logger.warning(f"[Sofascore H2H] orientasi TERBALIK ({home_team} vs {away_team}) → H2H di-flip")
                h2h = _flip_h2h(h2h)
            return h2h
    except SofascoreChallengeError as e:
        logger.warning(f"[Sofascore H2H] {e}")
        return _parse_h2h({}, {})


# ─── Data Parsers ──────────────────────────────────────────────────────────────

def _parse_lineups(data: dict) -> dict:
    """Parse lineup response → {home: {formation, starting, missing}, away: {...}}"""
    result = {}
    for side in ("home", "away"):
        side_data = data.get(side, {})
        players = side_data.get("players", [])

        starting = []
        bench = []
        for p in players:
            player = p.get("player", {})
            entry = {
                "name":      player.get("name", ""),
                "position":  p.get("position", player.get("position", "")),
                "number":    p.get("shirtNumber"),
                "player_id": player.get("id"),   # needed for player stats scraping
            }
            # Rating hanya ada untuk pertandingan yang sudah selesai
            rating = (p.get("statistics") or {}).get("rating")
            if rating:
                entry["rating"] = round(float(rating), 1)

            if p.get("substitute", False):
                bench.append(entry)
            else:
                starting.append(entry)

        missing = []
        for mp in side_data.get("missingPlayers", []):
            player = mp.get("player", {})
            missing.append({
                "name":      player.get("name", ""),
                "player_id": player.get("id"),          # needed for stats enrichment
                "type":      mp.get("type", "unknown"), # injury / suspension / doubt
                "reason":    mp.get("participationStatus", ""),
            })

        result[side] = {
            "formation": side_data.get("formation"),
            "starting":  starting,
            "bench":     bench,
            "missing":   missing,
            "manager":   (side_data.get("supportStaff") or [{}])[0].get("name") if side_data.get("supportStaff") else None,
        }
    return result


def _parse_statistics(data: dict) -> dict:
    """Parse statistics response → flat dict {home_possession, away_shots, ...}"""
    stats = {}
    stat_map = {
        "Ball possession":      "possession",
        "Total shots":          "shots",
        "Shots on target":      "shots_on_target",
        "Corner kicks":         "corners",
        "Yellow cards":         "yellow_cards",
        "Red cards":            "red_cards",
        "Expected goals":       "xg",
        "Big chances":          "big_chances",
        "Tackles":              "tackles",
        "Fouls":                "fouls",
        "Total passes":         "passes",
        "Accurate passes (%)":  "pass_accuracy",
    }

    for group in data.get("statistics", []):
        if group.get("period") != "ALL":
            continue
        for g in group.get("groups", []):
            for item in g.get("statisticsItems", []):
                key = stat_map.get(item.get("name", ""))
                if not key:
                    continue
                stats[f"home_{key}"] = _parse_stat_val(item.get("homeValue") or item.get("home"))
                stats[f"away_{key}"] = _parse_stat_val(item.get("awayValue") or item.get("away"))
    return stats


def _parse_h2h(agg_data: dict, events_data: dict) -> dict:
    """
    Parse H2H data:
    - agg_data: dari /h2h → {teamDuel, previousEventHomeTeam, previousEventAwayTeam}
    - events_data: dari /h2h/events → {events: [...]} (H2H meetings)
    """
    team_duel = agg_data.get("teamDuel") or {}
    result = {
        "home_wins": team_duel.get("homeWins", 0),
        "away_wins": team_duel.get("awayWins", 0),
        "draws":     team_duel.get("draws", 0),
        "events":    [],
        "home_form": [],
        "away_form": [],
    }

    def _parse_event(event: dict) -> dict:
        home_obj = event.get("homeTeam", {})
        away_obj = event.get("awayTeam", {})
        ts       = event.get("startTimestamp")
        tourn    = event.get("tournament", {})
        return {
            "home_team":  home_obj.get("name", ""),
            "away_team":  away_obj.get("name", ""),
            "home_score": event.get("homeScore", {}).get("current"),
            "away_score": event.get("awayScore", {}).get("current"),
            "match_date": datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else None,
            "competition": tourn.get("name", ""),
        }

    for event in events_data.get("events", [])[:5]:
        result["events"].append(_parse_event(event))

    for event in agg_data.get("previousEventHomeTeam", [])[:5]:
        result["home_form"].append(_parse_event(event))

    for event in agg_data.get("previousEventAwayTeam", [])[:5]:
        result["away_form"].append(_parse_event(event))

    return result


def _parse_incidents(data: dict) -> dict:
    """Parse incidents → goals, red_cards list."""
    goals = []
    reds = []
    for inc in data.get("incidents", []):
        inc_type = inc.get("incidentType", "")
        if inc_type == "goal":
            goals.append({
                "team":   "home" if inc.get("isHome") else "away",
                "player": (inc.get("player") or {}).get("name", ""),
                "minute": inc.get("time"),
            })
        elif inc_type == "card" and inc.get("incidentClass") == "red":
            reds.append({
                "team":   "home" if inc.get("isHome") else "away",
                "player": (inc.get("player") or {}).get("name", ""),
                "minute": inc.get("time"),
            })
    return {"goals": goals, "red_cards": reds}


def _parse_stat_val(val):
    if val is None:
        return None
    try:
        v = str(val).replace("%", "").strip()
        f = float(v)
        return int(f) if f == int(f) else f
    except (ValueError, TypeError):
        return None


# ─── Squad Player Stats (Fallback dari WhoScored) ─────────────────────────────

def _build_player_stat(pid: int, data: dict, team_name: str) -> dict | None:
    """Bentuk dict PlayerStats dari response /player/.../statistics/overall."""
    s = data.get("statistics", {})
    pinfo = data.get("player", {})
    name = pinfo.get("name", "") or pinfo.get("shortName", "")
    if not name:
        return None

    def _f(key):
        v = s.get(key)
        if v is None:
            return None
        try:
            return round(float(v), 3)
        except (TypeError, ValueError):
            return None

    def _i(key):
        v = s.get(key)
        if v is None:
            return None
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None

    apps = _i("appearances") or _i("matchesPlayed") or 0
    mins = _i("minutesPlayed")

    def _pg(key):
        """Per-game value: divide total by appearances."""
        v = _f(key)
        if v is None or not apps:
            return None
        return round(v / apps, 3)

    return {
        "player_id":    pid,
        "player_name":  name,
        "team_name":    team_name,
        "position":     pinfo.get("position") or pinfo.get("positionCategory"),
        "age":          pinfo.get("age"),
        "appearances":  apps,
        "minutes":      mins,
        "goals":        _f("goals"),
        "assists":      _f("goalAssist"),
        "yellow_cards": _f("yellowCards"),
        "red_cards":    _f("redCards"),
        "avg_rating":   _f("rating"),
        # Per-game stats
        "shots_pg":          _pg("totalScoringAtt") or _pg("shots"),
        "shots_on_target_pg": _pg("ontargetScoringAtt") or _pg("shotsOnTarget"),
        "key_passes_pg":     _pg("keyPass") or _pg("totalKeyPasses"),
        "dribbles_pg":       _pg("wonContest") or _pg("dribbles"),
        "tackles_pg":        _pg("totalTackle") or _pg("tackles"),
        "interceptions_pg":  _pg("interceptionAll") or _pg("interceptions"),
        "clearances_pg":     _pg("totalClearance") or _pg("clearances"),
        "aerial_won_pg":     _pg("aerialWon"),
        "aerial_won_pct":    _f("aerialWonPercentage"),
        "passes_pg":         _pg("totalPass") or _pg("passes"),
        "pass_accuracy":     _f("accuratePassesPercentage") or _f("passSuccess"),
        "long_balls_pg":     _pg("accurateLongBalls"),
        "big_chances_created_pg": _pg("bigChanceCreated"),
        "offsides_pg":       _pg("offsideGiven"),
        "fouls_pg":          _pg("foulsCommitted") or _pg("totalFoulsConceded"),
        "xg_total":          _f("expectedGoals"),
        "xa_total":          _f("expectedAssists"),
        "xg_pg":             _pg("expectedGoals"),
        "xa_pg":             _pg("expectedAssists"),
    }


def scrape_squad_player_stats(
    player_ids: list[int],
    tournament_id: int,
    season_id: int,
    team_name: str = "",
) -> list[dict]:
    """Scrape extended stats per pemain dari Sofascore (fallback WhoScored)."""
    results = []
    try:
        with make_session() as session:
            for pid in player_ids:
                data = api_get(
                    session,
                    f"/player/{pid}/unique-tournament/{tournament_id}/season/{season_id}/statistics/overall",
                )
                if not data:
                    logger.debug(f"[Sofascore] No stats for player_id={pid}")
                    continue
                result = _build_player_stat(pid, data, team_name)
                if not result:
                    continue
                results.append(result)
                logger.info(
                    f"[Sofascore] PlayerStats: {result['player_name']} (id={pid}) | "
                    f"G={result['goals']} A={result['assists']} "
                    f"Rating={result['avg_rating']} Apps={result['appearances']}"
                )
    except SofascoreChallengeError as e:
        logger.warning(f"[Sofascore] {e} — abort, {len(results)} player parsial")
    return results


def get_season_id(tournament_id: int) -> int | None:
    """Get current season ID untuk tournament."""
    try:
        with make_session() as session:
            return _get_season_id(session, tournament_id)
    except SofascoreChallengeError as e:
        logger.warning(f"[Sofascore] {e}")
        return None


# ─── Team Player Stats (tanpa lineup, langsung dari Sofascore team page) ──────

def scrape_team_player_stats_by_name(team_name: str, tournament_id: int) -> list[dict]:
    """Scrape player season stats dari Sofascore berdasarkan nama tim + tournament.
    Tidak butuh lineup — auto-discover team ID via API. Fallback WhoScored."""
    logger.info(f"[SofaPlayer] Scraping player stats for '{team_name}' (tournament={tournament_id})")

    def _sim(a: str, b: str) -> float:
        return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()

    results = []
    try:
        with make_session() as session:
            # 1. Season aktif
            season_id = _get_season_id(session, tournament_id)
            if not season_id:
                logger.warning(f"[SofaPlayer] Tidak dapat season_id untuk tournament {tournament_id}")
                return []

            # 2. Cari team_id via daftar tim di liga
            teams_data = api_get(
                session,
                f"/unique-tournament/{tournament_id}/season/{season_id}/teams",
            )
            if not teams_data:
                return []

            teams = teams_data.get("teams", [])
            best_id, best_score, best_name = None, 0.0, ""
            for t in teams:
                sc = _sim(t.get("name", ""), team_name)
                if sc > best_score:
                    best_score, best_id, best_name = sc, t.get("id"), t.get("name", "")

            if not best_id or best_score < 0.5:
                logger.warning(
                    f"[SofaPlayer] Tim '{team_name}' tidak ditemukan di tournament {tournament_id} "
                    f"(best='{best_name}' score={best_score:.2f})"
                )
                return []

            logger.info(
                f"[SofaPlayer] '{team_name}' → '{best_name}' (id={best_id}, score={best_score:.2f})"
            )

            # 3. Daftar pemain tim
            squad_data = api_get(session, f"/team/{best_id}/players")
            if not squad_data:
                logger.warning(f"[SofaPlayer] /team/{best_id}/players tidak ada data")
                return []

            player_ids = []
            for entry in squad_data.get("players", []):
                pid = (entry.get("player") or {}).get("id")
                if pid:
                    player_ids.append(pid)

            if not player_ids:
                logger.warning(f"[SofaPlayer] Tidak ada player ID dari squad data")
                return []

            logger.info(
                f"[SofaPlayer] {len(player_ids)} pemain ditemukan untuk '{best_name}' "
                f"(tournament={tournament_id}, season={season_id})"
            )

            # 4. Fetch stats per pemain
            for pid in player_ids:
                data = api_get(
                    session,
                    f"/player/{pid}/unique-tournament/{tournament_id}/season/{season_id}/statistics/overall",
                )
                if not data:
                    logger.debug(f"[SofaPlayer] No stats for player_id={pid}")
                    continue
                result = _build_player_stat(pid, data, team_name)
                if result:
                    results.append(result)

            logger.info(f"[SofaPlayer] '{best_name}': {len(results)} player stats fetched")
    except SofascoreChallengeError as e:
        logger.warning(f"[SofaPlayer] {e} — abort, {len(results)} player parsial")
    except Exception as e:
        logger.warning(f"[SofaPlayer] gagal untuk '{team_name}': {e}")
    return results
