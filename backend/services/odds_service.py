"""
OddsService — orchestrate fetching, saving, dan value bet detection.

Flow:
  1. fetch_and_save_odds(match_id) → ambil dari The Odds API (utama) + API-Football (fallback)
  2. get_odds_summary(match_id)    → return ringkasan odds untuk prompt Ollama
  3. detect_value_bets(match_id)   → bandingkan Ollama confidence vs implied prob
"""

import logging
from datetime import datetime, timezone
from difflib import SequenceMatcher
from sqlalchemy.orm import Session

from backend.models.database import Match, MatchOdds, Prediction
from backend.scraper.odds_api import fetch_odds as odds_api_fetch, LEAGUE_MAP as ODDS_API_LEAGUES

logger = logging.getLogger(__name__)

VALUE_BET_THRESHOLD = 0.07   # edge minimum 7% untuk dianggap value bet


def _similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def _match_team(db_name: str, api_name: str) -> bool:
    """Fuzzy match nama tim — toleransi perbedaan ejaan (Tottenham vs Tottenham Hotspur, dll)."""
    return _similarity(db_name, api_name) >= 0.75


def fetch_and_save_odds(match_id: int, db: Session) -> int:
    """
    Fetch odds dari API dan simpan ke tabel match_odds.
    Return jumlah baris yang disimpan.
    """
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        logger.error(f"Match {match_id} tidak ditemukan")
        return 0

    league = match.league
    saved  = 0

    # Hapus odds lama
    db.query(MatchOdds).filter(MatchOdds.match_id == match_id).delete()

    # --- The Odds API (utama) ---
    if league in ODDS_API_LEAGUES:
        events = odds_api_fetch(league)
        for ev in events:
            if (_match_team(match.home_team, ev["home_team"]) and
                    _match_team(match.away_team, ev["away_team"])):
                for bk in ev["bookmakers"]:
                    db.add(MatchOdds(
                        match_id=match_id,
                        source="the_odds_api",
                        bookmaker=bk["bookmaker"],
                        market=bk["market"],
                        home_odds=bk["home_odds"],
                        draw_odds=bk["draw_odds"],
                        away_odds=bk["away_odds"],
                        handicap_line=bk["handicap_line"],
                        over_under_line=bk["over_under_line"],
                        fetched_at=datetime.now(timezone.utc),
                    ))
                    saved += 1
                break  # satu match saja

    db.commit()
    logger.info(f"Odds saved for match {match_id}: {saved} rows")
    return saved


def get_odds_summary(match_id: int, db: Session) -> dict | None:
    """
    Return ringkasan odds yang diformat untuk Ollama prompt.
    {
        "h2h":    {"home": 2.10, "draw": 3.40, "away": 3.20, "count": 5,
                   "implied_home": 0.476, "implied_draw": 0.294, "implied_away": 0.312},
        "totals": {"line": 2.5, "over": 1.85, "under": 1.95,
                   "implied_over": 0.541, "implied_under": 0.513},
        "spreads":{"line": -0.5, "home": 1.90, "away": 1.90,
                   "implied_home": 0.526, "implied_away": 0.526},
        "fetched_at": "...",
        "bookmaker_count": N,
    }
    """
    odds = db.query(MatchOdds).filter(MatchOdds.match_id == match_id).all()
    if not odds:
        return None

    by_market: dict[str, list[MatchOdds]] = {}
    for o in odds:
        by_market.setdefault(o.market, []).append(o)

    result = {}
    fetched_at = max((o.fetched_at for o in odds), default=None)

    # --- h2h ---
    if "h2h" in by_market:
        rows = by_market["h2h"]
        home_avg = _avg([r.home_odds for r in rows if r.home_odds])
        draw_avg = _avg([r.draw_odds for r in rows if r.draw_odds])
        away_avg = _avg([r.away_odds for r in rows if r.away_odds])
        if home_avg and draw_avg and away_avg:
            imp_h = 1 / home_avg
            imp_d = 1 / draw_avg
            imp_a = 1 / away_avg
            total = imp_h + imp_d + imp_a
            result["h2h"] = {
                "home": home_avg, "draw": draw_avg, "away": away_avg,
                "count": len(rows),
                "implied_home": round(imp_h / total, 4),
                "implied_draw": round(imp_d / total, 4),
                "implied_away": round(imp_a / total, 4),
                "vig_pct": round((total - 1) * 100, 2),
            }

    # --- totals (Over/Under) ---
    if "totals" in by_market:
        rows = by_market["totals"]
        over_avg  = _avg([r.home_odds for r in rows if r.home_odds])
        under_avg = _avg([r.away_odds for r in rows if r.away_odds])
        line_avg  = _avg([r.over_under_line for r in rows if r.over_under_line])
        if over_avg and under_avg:
            imp_o = 1 / over_avg
            imp_u = 1 / under_avg
            total = imp_o + imp_u
            result["totals"] = {
                "line": line_avg, "over": over_avg, "under": under_avg,
                "implied_over":  round(imp_o / total, 4),
                "implied_under": round(imp_u / total, 4),
            }

    # --- spreads (Handicap) ---
    if "spreads" in by_market:
        rows = by_market["spreads"]
        home_avg = _avg([r.home_odds for r in rows if r.home_odds])
        away_avg = _avg([r.away_odds for r in rows if r.away_odds])
        line_avg = _avg([r.handicap_line for r in rows if r.handicap_line])
        if home_avg and away_avg:
            imp_h = 1 / home_avg
            imp_a = 1 / away_avg
            total = imp_h + imp_a
            result["spreads"] = {
                "line": line_avg, "home": home_avg, "away": away_avg,
                "implied_home": round(imp_h / total, 4),
                "implied_away": round(imp_a / total, 4),
            }

    if not result:
        return None

    result["fetched_at"]       = fetched_at.isoformat() if fetched_at else None
    result["bookmaker_count"]  = len(set(o.bookmaker for o in odds))
    return result


def detect_value_bets(match_id: int, db: Session) -> list[dict]:
    """
    Bandingkan Ollama confidence vs market implied probability.
    Update kolom is_value_bet + value_bet_edge di tabel predictions.
    Return list value bets yang terdeteksi.
    """
    summary = get_odds_summary(match_id, db)
    if not summary:
        return []

    predictions = db.query(Prediction).filter(Prediction.match_id == match_id).all()
    value_bets  = []

    for pred in predictions:
        confidence     = pred.confidence or 0.0
        implied_prob   = None
        pred_value     = (pred.prediction_value or "").lower()

        if pred.prediction_type == "1x2" and "h2h" in summary:
            h2h = summary["h2h"]
            if "home" in pred_value:
                implied_prob = h2h["implied_home"]
            elif "draw" in pred_value:
                implied_prob = h2h["implied_draw"]
            elif "away" in pred_value:
                implied_prob = h2h["implied_away"]

        elif pred.prediction_type == "over_under" and "totals" in summary:
            totals = summary["totals"]
            if "over" in pred_value:
                implied_prob = totals["implied_over"]
            elif "under" in pred_value:
                implied_prob = totals["implied_under"]

        elif pred.prediction_type in ("asian_handicap", "eu_handicap") and "spreads" in summary:
            spreads = summary["spreads"]
            if "home" in pred_value:
                implied_prob = spreads["implied_home"]
            elif "away" in pred_value:
                implied_prob = spreads["implied_away"]

        if implied_prob is not None:
            edge = confidence - implied_prob
            is_value = edge >= VALUE_BET_THRESHOLD

            pred.market_implied_prob = round(implied_prob, 4)
            pred.value_bet_edge      = round(edge, 4)
            pred.is_value_bet        = is_value

            if is_value:
                value_bets.append({
                    "prediction_type": pred.prediction_type,
                    "prediction_value": pred.prediction_value,
                    "confidence": confidence,
                    "implied_prob": implied_prob,
                    "edge": round(edge * 100, 1),  # dalam %
                })

    db.commit()
    logger.info(f"Value bets detected for match {match_id}: {len(value_bets)}")
    return value_bets


def get_raw_odds(match_id: int, db: Session) -> list[dict]:
    """Return semua baris odds untuk ditampilkan di UI."""
    odds = db.query(MatchOdds).filter(MatchOdds.match_id == match_id).all()
    return [
        {
            "id":              o.id,
            "source":          o.source,
            "bookmaker":       o.bookmaker,
            "market":          o.market,
            "home_odds":       o.home_odds,
            "draw_odds":       o.draw_odds,
            "away_odds":       o.away_odds,
            "handicap_line":   o.handicap_line,
            "over_under_line": o.over_under_line,
            "fetched_at":      o.fetched_at.isoformat() if o.fetched_at else None,
        }
        for o in odds
    ]


def _avg(vals: list) -> float | None:
    clean = [v for v in vals if v is not None]
    return round(sum(clean) / len(clean), 3) if clean else None
