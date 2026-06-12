"""
The Odds API scraper — https://the-odds-api.com
Free tier: 500 requests/bulan.

Markets yang diambil:
  h2h     → 1X2 (Home/Draw/Away)
  spreads → Asian/EU Handicap
  totals  → Over/Under

Set ODDS_API_KEY di file .env sebelum menggunakan.
"""

import os
import logging
import requests
from datetime import datetime

logger = logging.getLogger(__name__)

BASE_URL = "https://api.the-odds-api.com/v4"

LEAGUE_MAP = {
    "Premier League": "soccer_epl",
    "La Liga":        "soccer_spain_la_liga",
    "Serie A":        "soccer_italy_serie_a",
    "Bundesliga":     "soccer_germany_bundesliga",
    "Ligue 1":        "soccer_france_ligue_one",
    # Fallback NT/cup (saat Sofascore ke-flag). WC + Libertadores + Sudamericana
    # diverifikasi aktif 2026-06 (70 events WC). Sisanya musiman — sport_key salah/
    # tak aktif → fetch return [] graceful (tak merusak).
    "FIFA World Cup":          "soccer_fifa_world_cup",
    "CONMEBOL Libertadores":   "soccer_conmebol_copa_libertadores",
    "CONMEBOL Sudamericana":   "soccer_conmebol_copa_sudamericana",
    "Champions League":        "soccer_uefa_champs_league",
    "Europa League":           "soccer_uefa_europa_league",
    "Championship":            "soccer_efl_champ",
    "Eredivisie":              "soccer_netherlands_eredivisie",
    "Primeira Liga":           "soccer_portugal_primeira_liga",
    "MLS":                     "soccer_usa_mls",
    "Brasileirão Série A":     "soccer_brazil_campeonato",
}

# Bookmaker prioritas (EU region)
PRIORITY_BOOKMAKERS = ["bet365", "pinnacle", "unibet", "betway", "williamhill", "1xbet"]


def _get_api_key() -> str | None:
    key = os.getenv("ODDS_API_KEY", "")
    if not key or key == "your_odds_api_key_here":
        logger.warning("ODDS_API_KEY tidak diset di .env")
        return None
    return key


def fetch_odds(league: str) -> list[dict]:
    """
    Fetch pre-match odds untuk satu liga.
    Return list of dict per match dengan struktur:
    {
        "home_team": str,
        "away_team": str,
        "commence_time": datetime,
        "bookmakers": [
            {
                "bookmaker": str,
                "market": "h2h"|"spreads"|"totals",
                "home_odds": float,
                "draw_odds": float | None,
                "away_odds": float | None,
                "handicap_line": float | None,
                "over_under_line": float | None,
            }
        ]
    }
    """
    api_key = _get_api_key()
    if not api_key:
        return []

    sport_key = LEAGUE_MAP.get(league)
    if not sport_key:
        logger.error(f"League '{league}' tidak ada di LEAGUE_MAP odds_api")
        return []

    params = {
        "apiKey":    api_key,
        "regions":   "eu",
        "markets":   "h2h,spreads,totals",
        "oddsFormat":"decimal",
        "dateFormat":"iso",
    }

    # timeout=(connect, read): jaringan VM bisa lambat connect ke CDN the-odds-api
    # (~10s observed) → connect 30s + read 30s, plus 2 retry. Quota TIDAK terbakar
    # saat connect gagal (request belum sampai server).
    import time as _t
    events = None
    last_err = None
    for attempt in range(3):
        try:
            resp = requests.get(
                f"{BASE_URL}/sports/{sport_key}/odds",
                params=params,
                timeout=(30, 30),
            )
            remaining = resp.headers.get("x-requests-remaining", "?")
            used = resp.headers.get("x-requests-used", "?")
            logger.info(f"The Odds API [{league}]: quota used={used}, remaining={remaining}")
            resp.raise_for_status()
            events = resp.json()
            break
        except requests.RequestException as e:
            last_err = e
            logger.warning(f"The Odds API [{league}] attempt {attempt+1}/3: {type(e).__name__}")
            _t.sleep(2 * (attempt + 1))
    if events is None:
        logger.error(f"The Odds API request error [{league}] (3 attempts): {last_err}")
        return []

    results = []
    for event in events:
        home_team = event.get("home_team", "")
        away_team = event.get("away_team", "")
        commence  = event.get("commence_time")
        try:
            commence_dt = datetime.fromisoformat(commence.replace("Z", "+00:00"))
        except Exception:
            commence_dt = None

        bookmakers_data = []
        for bk in event.get("bookmakers", []):
            bk_key  = bk.get("key", "")
            bk_name = bk.get("title", bk_key)

            for mkt in bk.get("markets", []):
                mkt_key = mkt.get("key")
                outcomes = {o["name"]: o["price"] for o in mkt.get("outcomes", [])}

                entry = {
                    "bookmaker":      bk_name,
                    "market":         mkt_key,
                    "home_odds":      None,
                    "draw_odds":      None,
                    "away_odds":      None,
                    "handicap_line":  None,
                    "over_under_line":None,
                }

                if mkt_key == "h2h":
                    entry["home_odds"] = outcomes.get(home_team)
                    entry["draw_odds"] = outcomes.get("Draw")
                    entry["away_odds"] = outcomes.get(away_team)

                elif mkt_key == "spreads":
                    # spreads: Over = home team handicap
                    for o in mkt.get("outcomes", []):
                        if o["name"] == home_team:
                            entry["home_odds"]    = o["price"]
                            entry["handicap_line"]= o.get("point")
                        elif o["name"] == away_team:
                            entry["away_odds"] = o["price"]

                elif mkt_key == "totals":
                    for o in mkt.get("outcomes", []):
                        if o["name"] == "Over":
                            entry["home_odds"]        = o["price"]
                            entry["over_under_line"]  = o.get("point")
                        elif o["name"] == "Under":
                            entry["away_odds"] = o["price"]

                bookmakers_data.append(entry)

        results.append({
            "home_team":     home_team,
            "away_team":     away_team,
            "commence_time": commence_dt,
            "bookmakers":    bookmakers_data,
            "source":        "the_odds_api",
        })

    logger.info(f"The Odds API: {len(results)} events untuk {league}")
    return results


_odds_cache: dict = {}        # {sport_key: (ts, events)}
_CACHE_TTL = 900              # 15 menit — 1 call cover semua match satu turnamen


def _fetch_odds_cached(league: str) -> list[dict]:
    import time as _t
    sk = LEAGUE_MAP.get(league)
    if not sk:
        return []
    hit = _odds_cache.get(sk)
    if hit and (_t.time() - hit[0]) < _CACHE_TTL:
        return hit[1]
    events = fetch_odds(league)
    _odds_cache[sk] = (_t.time(), events)
    return events


def fetch_match_odds(home_team: str, away_team: str, league: str,
                     match_date=None) -> list[dict]:
    """Fallback per-match (saat Sofascore gagal). Fuzzy-match 1 event dari
    turnamen (di-cache) lalu rata-ratakan odds antar bookmaker → list dict siap
    MatchOdds (h2h/spreads/totals). Orientasi mengikuti home/away KITA.
    Return [] bila liga tak ada di map / event tak ketemu / tak ada odds.
    """
    from difflib import SequenceMatcher
    from datetime import timedelta

    if league not in LEAGUE_MAP:
        logger.info(f"[OddsAPI-fallback] '{league}' tak ada di LEAGUE_MAP — skip")
        return []
    events = _fetch_odds_cached(league)
    if not events:
        return []

    def _sim(a, b):
        a, b = (a or "").lower().strip(), (b or "").lower().strip()
        r = SequenceMatcher(None, a, b).ratio()
        return max(r, 0.85) if (a in b or b in a) else r

    best, best_sc, best_swap = None, 0.0, False
    for ev in events:
        eh, ea = ev.get("home_team"), ev.get("away_team")
        normal = _sim(home_team, eh) + _sim(away_team, ea)
        swap = _sim(home_team, ea) + _sim(away_team, eh)
        sc = max(normal, swap)
        if match_date and ev.get("commence_time"):
            try:
                if abs((ev["commence_time"].replace(tzinfo=None) - match_date).days) > 2:
                    continue  # tanggal jauh → bukan match yang sama
            except Exception:
                pass
        if sc > best_sc:
            best_sc, best, best_swap = sc, ev, (swap > normal)
    if not best or best_sc < 1.5:   # rata-rata kedua tim ≥0.75
        logger.info(f"[OddsAPI-fallback] event tak ketemu utk {home_team} vs {away_team} [{league}] (best={best_sc:.2f})")
        return []

    # Agregasi consensus per market (rata-rata antar bookmaker)
    agg: dict[str, dict] = {}
    for bk in best["bookmakers"]:
        m = bk["market"]
        agg.setdefault(m, {"home": [], "draw": [], "away": [], "line": []})
        if bk.get("home_odds"): agg[m]["home"].append(bk["home_odds"])
        if bk.get("draw_odds"): agg[m]["draw"].append(bk["draw_odds"])
        if bk.get("away_odds"): agg[m]["away"].append(bk["away_odds"])
        ln = bk.get("handicap_line") if bk.get("handicap_line") is not None else bk.get("over_under_line")
        if ln is not None: agg[m]["line"].append(ln)

    def _avg(xs): return round(sum(xs) / len(xs), 3) if xs else None
    # Orientasi: bila event terbalik vs kita, tukar home↔away (line AH dinegasikan)
    out = []
    _MKT = {"h2h": "h2h", "spreads": "spreads", "totals": "totals"}
    for m, d in agg.items():
        if m not in _MKT:
            continue
        h, dr, a = _avg(d["home"]), _avg(d["draw"]), _avg(d["away"])
        ln = round(sum(d["line"]) / len(d["line"]), 2) if d["line"] else None
        if best_swap and m in ("h2h", "spreads"):
            h, a = a, h
            if m == "spreads" and ln is not None:
                ln = -ln
        row = {
            "source": "the_odds_api", "bookmaker": "consensus", "market": _MKT[m],
            "home_odds": h, "draw_odds": dr, "away_odds": a,
            "handicap_line": ln if m == "spreads" else None,
            "over_under_line": ln if m == "totals" else None,
        }
        if row["home_odds"]:
            out.append(row)
    logger.info(
        f"[OddsAPI-fallback] {home_team} vs {away_team} [{league}]: {len(out)} markets "
        f"(match='{best['home_team']} vs {best['away_team']}', swap={best_swap})"
    )
    return out


def get_consensus_odds(league: str) -> dict:
    """
    Return dict {(home_team, away_team): {market: avg_odds}}.
    Average odds dari semua bookmaker per market.
    """
    events = fetch_odds(league)
    consensus = {}

    for ev in events:
        key = (ev["home_team"], ev["away_team"])
        markets: dict[str, list] = {}

        for bk in ev["bookmakers"]:
            mkt = bk["market"]
            if mkt not in markets:
                markets[mkt] = []
            markets[mkt].append(bk)

        # Average per market
        summary = {}
        for mkt, entries in markets.items():
            home_list = [e["home_odds"] for e in entries if e["home_odds"]]
            draw_list = [e["draw_odds"] for e in entries if e["draw_odds"]]
            away_list = [e["away_odds"] for e in entries if e["away_odds"]]
            line_list = [e.get("handicap_line") or e.get("over_under_line") for e in entries if e.get("handicap_line") or e.get("over_under_line")]

            summary[mkt] = {
                "home_odds": round(sum(home_list)/len(home_list), 3) if home_list else None,
                "draw_odds": round(sum(draw_list)/len(draw_list), 3) if draw_list else None,
                "away_odds": round(sum(away_list)/len(away_list), 3) if away_list else None,
                "line":      round(sum(line_list)/len(line_list), 2) if line_list else None,
                "bookmaker_count": len(entries),
            }
        consensus[key] = summary

    return consensus
