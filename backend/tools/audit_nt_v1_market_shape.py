"""
NT V1 Market-Shape Diagnostic — Phase 35.

Audits whether the shadow_v2_pit_candidate_v1 (NT V1) is selecting the right
market *shape* for the underlying model signal.

Two main concerns from the 4 forward-sample losses:
  1. Dog ML (Away/Home at big odds) — model may be correct that the match is
     competitive, but Away ML is the wrong shape; X2/draw-aware would capture
     the "dog not-lose" reality.
  2. Under 2.5 blowout risk — model total λ may be low but one-sided favorite
     λ creates blowout potential that invalidates the Under.

This tool is READ-ONLY diagnostic only:
  - No Prediction writes.
  - No Match.best_bet update.
  - No LLM call.
  - No calibration fitting.
  - No production activation.
  - No candidate contract mutation.
  - No market selection change.
  - No auto bet.
  - Bookmaker: 1xBet only.
  - Shadow evidence table only.

Usage:
  PYTHONPATH=. venv/bin/python -m backend.tools.audit_nt_v1_market_shape \\
    --candidate-contract shadow_v2_pit_candidate_v1 \\
    --competition-scope national_team \\
    --odds-bookmaker 1xBet \\
    --min-ended-matches 100 \\
    --output-json /tmp/nt_v1_market_shape_audit.json
"""
from __future__ import annotations

import argparse
import json
import logging
from typing import Optional

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

_CANDIDATE_CONTRACT_ID = "shadow_v2_pit_candidate_v1"
_COMPETITION_SCOPE     = "national_team"
_BOOKMAKER             = "1xBet"

_DOG_ML_ODDS_THRESHOLD     = 4.00   # raw_odds >= this → underdog ML signal
_DOG_ML_ANOMALY_ODDS       = 6.00   # >= this AND edge >= 0.10 → anomaly
_DOG_ML_ANOMALY_EDGE       = 0.10
_FAVORITE_IMPLIED_HIGH     = 0.60   # implied >= this → "big favorite"
_FAVORITE_IMPLIED_BLOWOUT  = 0.65   # >= this + λ_fav >= 1.80 → blowout risk
_LAMBDA_FAV_BLOWOUT        = 1.80
_LAMBDA_TOTAL_CONFLICT_CAP = 2.40   # total λ <= this but λ_fav >= 1.80 → conflict
_FADE_EDGE_THRESHOLD       = 0.10   # model prob <= implied − this → fade signal
_MIN_MONITORING            = 20     # FORWARD_SAMPLE_MIN_20_NOT_MET
_MIN_CALIBRATION           = 100    # FORWARD_SAMPLE_MIN_100_NOT_MET
_MIN_ENDED                 = 100    # for blowout rate claims

# ── Frozen candidate evidence (Phase 33 — 4 rows) ────────────────────────────

_FROZEN_FIXTURES: list[dict] = [
    {
        "fixture":          "Spain vs Saudi Arabia",
        "match_id":         15802,
        "original_market":  "over_under",
        "original_sel":     "Under 2.5",
        "original_result":  "LOSS",
        "actual_score":     "4-0",
        "home_score":       4,
        "away_score":       0,
        "actual_result":    "H",
        "lambda_home":      2.123,
        "lambda_away":      0.613,
        "lambda_total":     2.736,
        "raw_odds":         3.02,
        "edge":             0.1896,
        "model_prob":       0.4848,
        "devig_implied":    0.2952,
    },
    {
        "fixture":          "Belgium vs IR Iran",
        "match_id":         15803,
        "original_market":  "1x2",
        "original_sel":     "Away",
        "original_result":  "LOSS",
        "actual_score":     "0-0",
        "home_score":       0,
        "away_score":       0,
        "actual_result":    "D",
        "lambda_home":      1.664,
        "lambda_away":      1.166,
        "lambda_total":     2.830,
        "raw_odds":         8.35,
        "edge":             0.1519,
        "model_prob":       0.2672,
        "devig_implied":    0.1153,
    },
    {
        "fixture":          "Uruguay vs Cape Verde",
        "match_id":         15804,
        "original_market":  "1x2",
        "original_sel":     "Away",
        "original_result":  "LOSS",
        "actual_score":     "2-2",
        "home_score":       2,
        "away_score":       2,
        "actual_result":    "D",
        "lambda_home":      0.991,
        "lambda_away":      0.801,
        "lambda_total":     1.792,
        "raw_odds":         9.15,
        "edge":             0.1794,
        "model_prob":       0.2843,
        "devig_implied":    0.1049,
    },
    {
        "fixture":          "New Zealand vs Egypt",
        "match_id":         15805,
        "original_market":  "over_under",
        "original_sel":     "Under 2.5",
        "original_result":  "LOSS",
        "actual_score":     "1-3",
        "home_score":       1,
        "away_score":       3,
        "actual_result":    "A",
        "lambda_home":      0.652,
        "lambda_away":      1.197,
        "lambda_total":     1.849,
        "raw_odds":         1.803,
        "edge":             0.1811,
        "model_prob":       0.7175,
        "devig_implied":    0.5364,
    },
]


# ── Classifier helpers ────────────────────────────────────────────────────────

def is_dog_ml_signal(row: dict) -> bool:
    """Selection is ML on a team with raw_odds >= DOG_ML_ODDS_THRESHOLD."""
    market = row.get("market", "")
    sel    = row.get("selection", "") or ""
    odds   = row.get("raw_odds") or 0.0
    if market != "1x2" or sel not in ("Home", "Away"):
        return False
    return odds >= _DOG_ML_ODDS_THRESHOLD


def is_dog_ml_anomaly(row: dict) -> bool:
    """raw_odds >= 6.00 AND edge >= 0.10."""
    return (
        is_dog_ml_signal(row)
        and (row.get("raw_odds") or 0.0) >= _DOG_ML_ANOMALY_ODDS
        and (row.get("edge") or 0.0) >= _DOG_ML_ANOMALY_EDGE
    )


def is_dog_not_lose(row: dict) -> bool:
    """Selected underdog won or drew (not-lose)."""
    if not is_dog_ml_signal(row):
        return False
    sel    = row.get("selection", "")
    actual = row.get("actual_result") or ""
    if sel == "Away":
        return actual in ("A", "D")
    if sel == "Home":
        return actual in ("H", "D")
    return False


def is_dog_ml_win(row: dict) -> bool:
    """Selected underdog won outright."""
    if not is_dog_ml_signal(row):
        return False
    sel    = row.get("selection", "")
    actual = row.get("actual_result") or ""
    return (sel == "Away" and actual == "A") or (sel == "Home" and actual == "H")


def is_dog_draw_only(row: dict) -> bool:
    """Selected underdog drew — not a full ML win."""
    if not is_dog_ml_signal(row):
        return False
    actual = row.get("actual_result") or ""
    return actual == "D"


def is_under_25(row: dict) -> bool:
    return row.get("market") == "over_under" and "Under 2.5" in (row.get("selection") or "")


def is_under_blowout_loss(row: dict) -> bool:
    """Under 2.5 selected but total goals >= 4."""
    if not is_under_25(row):
        return False
    if row.get("market_result") != "LOSS":
        return False
    total = (row.get("home_score") or 0) + (row.get("away_score") or 0)
    return total >= 4


def is_favorite_blowout_risk(row: dict) -> bool:
    """Favorite implied >= 0.65 AND favorite λ >= 1.80."""
    implied = row.get("devig_implied_prob") or row.get("devig_implied") or 0.0
    lam_home = row.get("lambda_home") or 0.0
    lam_away = row.get("lambda_away") or 0.0
    if implied >= _FAVORITE_IMPLIED_BLOWOUT:
        # model pick is the team with lower implied (underdog) — fav is the other
        # if selection=Under, check bigger λ
        lam_fav = max(lam_home, lam_away)
        return lam_fav >= _LAMBDA_FAV_BLOWOUT
    return False


def is_total_lambda_conflict(row: dict) -> bool:
    """Total λ <= 2.40 but max side λ >= 1.80 — imbalanced."""
    lam_total = row.get("lambda_total") or 0.0
    lam_home  = row.get("lambda_home") or 0.0
    lam_away  = row.get("lambda_away") or 0.0
    return lam_total <= _LAMBDA_TOTAL_CONFLICT_CAP and max(lam_home, lam_away) >= _LAMBDA_FAV_BLOWOUT


def is_favorite_fade_signal(row: dict, market_implied_fav: float) -> bool:
    """Market favorite implied >= 0.60 AND model prob for fav <= implied − 0.10."""
    if market_implied_fav < _FAVORITE_IMPLIED_HIGH:
        return False
    model_fav_prob = 1.0 - (row.get("model_prob") or 0.0)
    return model_fav_prob <= market_implied_fav - _FADE_EDGE_THRESHOLD


def compute_tags(row: dict) -> list[str]:
    """Produce diagnostic tag strings for a single evidence row."""
    tags: list[str] = []
    if is_dog_ml_signal(row):
        tags.append("DOG_ML_MARKET_SHAPE_RISK")
        if is_dog_not_lose(row) and row.get("market_result") == "LOSS":
            tags.append("DOG_NOT_LOSE_BUT_ML_LOSS")
        if is_dog_draw_only(row) and row.get("market_result") == "LOSS":
            tags.append("FAVORITE_FADE_SIGNAL")
    if is_under_25(row):
        lam_home = row.get("lambda_home") or 0.0
        lam_away = row.get("lambda_away") or 0.0
        lam_fav = max(lam_home, lam_away)
        # For Under picks, devig_implied_prob is the O/U implied, NOT the 1x2 favorite
        # implied. Use lambda directly to detect one-sided blowout risk.
        if lam_fav >= _LAMBDA_FAV_BLOWOUT:
            tags.append("UNDER_BLOWOUT_RISK")
        if is_total_lambda_conflict(row):
            tags.append("UNDER_TOTAL_LAMBDA_CONFLICT")
    return tags


# ── Tournament form as-of guard ───────────────────────────────────────────────

def _tournament_form_asof(
    db,
    team_name: str,
    competition: str,
    cutoff_dt,
    target_match_id: int,
) -> dict:
    """Return prior match stats for team in competition strictly before cutoff_dt."""
    from backend.models.database import Match
    from sqlalchemy import and_, or_

    rows = (
        db.query(Match)
        .filter(
            Match.league == competition,
            Match.status == "finished",
            Match.match_date < cutoff_dt,
            Match.id != target_match_id,
            or_(Match.home_team == team_name, Match.away_team == team_name),
        )
        .order_by(Match.match_date.desc())
        .limit(10)
        .all()
    )

    if len(rows) < 2:
        return {
            "team_name":            team_name,
            "matches_before_cutoff": len(rows),
            "goals_for":            None,
            "goals_against":        None,
            "goal_diff":            None,
            "points_proxy":         None,
            "status":               "LOW_SAMPLE" if rows else "SAFE_UNAVAILABLE",
        }

    gf = ga = pts = 0
    for m in rows:
        hs = m.home_score or 0
        as_ = m.away_score or 0
        if m.home_team == team_name:
            gf += hs; ga += as_
            if hs > as_:   pts += 3
            elif hs == as_: pts += 1
        else:
            gf += as_; ga += hs
            if as_ > hs:   pts += 3
            elif as_ == hs: pts += 1

    return {
        "team_name":            team_name,
        "matches_before_cutoff": len(rows),
        "goals_for":            gf,
        "goals_against":        ga,
        "goal_diff":            gf - ga,
        "points_proxy":         pts,
        "status":               "SAFE",
    }


def _tournament_form_tags(home_form: dict, away_form: dict, market: str, sel: str) -> list[str]:
    tags: list[str] = []
    if home_form.get("status") == "SAFE":
        if home_form["goals_for"] >= 3 * home_form["matches_before_cutoff"] * 0.8:
            tags.append("TOURNAMENT_ATTACK_SURGE_HOME")
        if home_form["goals_against"] >= 2 * home_form["matches_before_cutoff"]:
            tags.append("TOURNAMENT_DEFENSE_WEAKNESS_HOME")
    if away_form.get("status") == "SAFE":
        if away_form["goals_for"] >= 3 * away_form["matches_before_cutoff"] * 0.8:
            tags.append("TOURNAMENT_ATTACK_SURGE_AWAY")
        if away_form["goals_against"] >= 2 * away_form["matches_before_cutoff"]:
            tags.append("TOURNAMENT_DEFENSE_WEAKNESS_AWAY")

    # If home team has attack surge and we're picking Under, flag conflict
    if "TOURNAMENT_ATTACK_SURGE_HOME" in tags and "Under" in (sel or ""):
        tags.append("TOURNAMENT_FORM_CONFLICTS_UNDER")
    if "TOURNAMENT_ATTACK_SURGE_AWAY" in tags and "Under" in (sel or ""):
        tags.append("TOURNAMENT_FORM_CONFLICTS_UNDER")
    # If away team has surge but model picks Away ML, sanity-check
    if "TOURNAMENT_ATTACK_SURGE_AWAY" not in tags and "Away" == sel and market == "1x2":
        tags.append("TOURNAMENT_FORM_CONFLICTS_DOG_ML")

    return tags


# ── Dog ML shape analysis ─────────────────────────────────────────────────────

def _dog_ml_shape(rows: list[dict]) -> dict:
    dog_rows = [r for r in rows if is_dog_ml_signal(r)]
    ended    = [r for r in dog_rows if r.get("market_result") in ("WIN", "LOSS", "PUSH")]

    n           = len(dog_rows)
    n_win       = sum(1 for r in ended if is_dog_ml_win(r))
    n_draw_only = sum(1 for r in ended if is_dog_draw_only(r))
    n_not_lose  = sum(1 for r in ended if is_dog_not_lose(r))
    n_ended     = len(ended)

    win_rate     = round(n_win / n_ended, 4)      if n_ended else None
    not_lose_rt  = round(n_not_lose / n_ended, 4) if n_ended else None
    draw_gap     = round((not_lose_rt - win_rate), 4) if (win_rate is not None and not_lose_rt is not None) else None
    avg_edge     = round(sum(r.get("edge") or 0 for r in dog_rows) / n, 4) if n else None
    avg_odds     = round(sum(r.get("raw_odds") or 0 for r in dog_rows) / n, 4) if n else None

    # Shadow ROI: ML pick
    roi_ml = None
    if ended:
        pnl = sum((r.get("raw_odds", 1) - 1) if is_dog_ml_win(r) else -1.0 for r in ended)
        roi_ml = round(pnl / len(ended), 4)

    # Shadow ROI X2 proxy: count "win or draw" as success
    roi_x2 = None
    if ended:
        # X2 implied odds = 1 / not_lose_rate (rough proxy for comparison only)
        # Use actual not-lose count as wins, rest as losses; odds proxy = 1 / avg_not_lose_rate
        if not_lose_rt and not_lose_rt > 0:
            x2_proxy_odds = round(1 / not_lose_rt, 2)
        else:
            x2_proxy_odds = None
        if x2_proxy_odds:
            pnl = sum((x2_proxy_odds - 1) if is_dog_not_lose(r) else -1.0 for r in ended)
            roi_x2 = round(pnl / len(ended), 4)

    status = "OK" if n_ended >= _MIN_MONITORING else "INSUFFICIENT_SAMPLE"

    return {
        "sample_count":           n,
        "ended_count":            n_ended,
        "dog_ml_signal_count":    n,
        "dog_ml_win_count":       n_win,
        "dog_draw_only_count":    n_draw_only,
        "dog_not_lose_count":     n_not_lose,
        "dog_ml_win_rate":        win_rate,
        "dog_not_lose_rate":      not_lose_rt,
        "draw_conversion_gap":    draw_gap,
        "avg_edge":               avg_edge,
        "avg_odds":               avg_odds,
        "roi_ml_shadow":          roi_ml,
        "roi_x2_proxy_shadow":    roi_x2,
        "status":                 status,
    }


# ── Favorite fade analysis ────────────────────────────────────────────────────

def _favorite_fade(rows: list[dict]) -> dict:
    """Matches where market favorite implied >= 0.60 AND model disagrees."""
    # For 1x2 rows with an implied prob for the model's pick, the market favorite
    # is the team with the lower implied odds (highest implied prob).
    # In our data: devig_implied_prob is the implied for the model's pick.
    # The market favorite implied = 1 - devig_implied_prob (very rough for ML only).
    # For accurate analysis we'd need full h2h odds; use what we have.

    mkt_fav_rows = [
        r for r in rows
        if r.get("market") == "1x2"
        and (1.0 - (r.get("devig_implied_prob") or 0.0)) >= _FAVORITE_IMPLIED_HIGH
    ]
    ended = [r for r in mkt_fav_rows if r.get("market_result") in ("WIN", "LOSS", "PUSH")]
    n_ended = len(ended)

    # Market fav win = our pick (the dog) didn't win → market fav won
    n_fav_win     = sum(1 for r in ended if r.get("market_result") == "LOSS" and not is_dog_not_lose(r))
    n_fav_not_win = n_ended - n_fav_win

    avg_mkt_fav_implied = None
    avg_model_fav_prob  = None
    if mkt_fav_rows:
        avg_mkt_fav_implied = round(
            sum(1.0 - (r.get("devig_implied_prob") or 0.0) for r in mkt_fav_rows) / len(mkt_fav_rows), 4
        )
        avg_model_fav_prob = round(
            sum(1.0 - (r.get("model_prob") or 0.0) for r in mkt_fav_rows) / len(mkt_fav_rows), 4
        )

    draw_rate = None
    dog_win_rate = None
    if n_ended:
        draw_rate    = round(sum(1 for r in ended if (r.get("actual_result") or "") == "D") / n_ended, 4)
        dog_win_rate = round(sum(1 for r in ended if is_dog_ml_win(r)) / n_ended, 4)

    status = "OK" if n_ended >= _MIN_MONITORING else "INSUFFICIENT_SAMPLE"

    return {
        "sample_count":                   len(mkt_fav_rows),
        "ended_count":                    n_ended,
        "market_favorite_win_rate":       round(n_fav_win / n_ended, 4)     if n_ended else None,
        "market_favorite_not_win_rate":   round(n_fav_not_win / n_ended, 4) if n_ended else None,
        "model_fade_success_rate":        round(n_fav_not_win / n_ended, 4) if n_ended else None,
        "draw_rate_when_fading_favorite": draw_rate,
        "dog_win_rate_when_fading_favorite": dog_win_rate,
        "avg_market_favorite_implied":    avg_mkt_fav_implied,
        "avg_model_favorite_prob":        avg_model_fav_prob,
        "status":                         status,
    }


# ── Under 2.5 shape analysis ──────────────────────────────────────────────────

def _under_25_shape(rows: list[dict]) -> dict:
    u_rows = [r for r in rows if is_under_25(r)]
    ended  = [r for r in u_rows if r.get("market_result") in ("WIN", "LOSS", "PUSH")]
    n_ended = len(ended)

    n_win    = sum(1 for r in ended if r.get("market_result") == "WIN")
    n_loss   = sum(1 for r in ended if r.get("market_result") == "LOSS")
    n_blowout = sum(1 for r in ended if is_under_blowout_loss(r))

    avg_total_lam = None
    avg_fav_lam   = None
    if u_rows:
        avg_total_lam = round(sum(r.get("lambda_total") or 0 for r in u_rows) / len(u_rows), 4)
        avg_fav_lam   = round(sum(max(r.get("lambda_home") or 0, r.get("lambda_away") or 0) for r in u_rows) / len(u_rows), 4)

    # Cross-confed: competition_scope = national_team; treat all rows as cross-confed by default
    # In this dataset we don't track intra-conf vs cross-conf at row level, so all NT = cross-confed proxy
    cc_rows   = [r for r in u_rows if (r.get("competition_scope") or "national_team") == "national_team"]
    cc_ended  = [r for r in cc_rows if r.get("market_result") in ("WIN", "LOSS", "PUSH")]
    cc_wins   = sum(1 for r in cc_ended if r.get("market_result") == "WIN")
    cc_win_rate = round(cc_wins / len(cc_ended), 4) if cc_ended else None

    status = "OK" if n_ended >= _MIN_MONITORING else "INSUFFICIENT_SAMPLE"

    return {
        "sample_count":             len(u_rows),
        "ended_count":              n_ended,
        "under_signal_count":       len(u_rows),
        "under_win_count":          n_win,
        "under_loss_count":         n_loss,
        "under_blowout_loss_count": n_blowout,
        "under_win_rate":           round(n_win / n_ended, 4)     if n_ended else None,
        "blowout_loss_rate":        round(n_blowout / n_ended, 4) if n_ended else None,
        "avg_total_lambda":         avg_total_lam,
        "avg_favorite_lambda":      avg_fav_lam,
        "cross_confed_under_count": len(cc_rows),
        "cross_confed_under_win_rate": cc_win_rate,
        "status":                   status,
    }


# ── Frozen candidate context ──────────────────────────────────────────────────

def _frozen_candidate_context(db) -> list[dict]:
    """Produce market-shape context for the 4 Phase-33 frozen candidates."""
    from backend.models.database import Match

    out: list[dict] = []
    for frozen in _FROZEN_FIXTURES:
        m = db.query(Match).filter(Match.id == frozen["match_id"]).first()

        home_score = frozen["home_score"]
        away_score = frozen["away_score"]
        actual_res = frozen["actual_result"]
        sel        = frozen["original_sel"]
        market     = frozen["original_market"]
        odds       = frozen["raw_odds"]
        edge       = frozen["edge"]
        model_prob = frozen["model_prob"]
        implied    = frozen["devig_implied"]
        lam_home   = frozen["lambda_home"]
        lam_away   = frozen["lambda_away"]
        lam_total  = frozen["lambda_total"]

        # Build a mini row dict so classifiers can work
        row = {
            "market":           market,
            "selection":        sel.replace(" 2.5", "").strip() if "2.5" in sel else sel,
            "raw_odds":         odds,
            "edge":             edge,
            "model_prob":       model_prob,
            "devig_implied_prob": implied,
            "devig_implied":    implied,
            "lambda_home":      lam_home,
            "lambda_away":      lam_away,
            "lambda_total":     lam_total,
            "home_score":       home_score,
            "away_score":       away_score,
            "actual_result":    actual_res,
            "market_result":    frozen["original_result"],
            "competition_scope": "national_team",
        }
        # Restore full selection for under check
        if "Under" in sel:
            row["selection"] = sel

        dog_signal  = is_dog_ml_signal(row)
        dog_not_lose = is_dog_not_lose(row)
        dog_draw    = is_dog_draw_only(row)
        dog_win     = is_dog_ml_win(row)

        # Favorite fade: market fav implied = 1 − model_pick_implied
        mkt_fav_impl = 1.0 - implied
        fade_success = actual_res in ("D", ) or (
            actual_res == "H" and sel == "Away"  # Away dog → H = fav wins, no fade
        )
        # Correct fade_success: fav didn't win outright
        if sel == "Away":
            fade_success = actual_res in ("D", "A")   # fav didn't win
        elif sel == "Home":
            fade_success = actual_res in ("D", "H")
        else:
            fade_success = False

        total_goals = home_score + away_score
        blowout_loss = market == "over_under" and "Under" in sel and total_goals >= 4

        # Diagnostic tags
        diag_tags = compute_tags(row)

        # Tournament form as-of
        competition = m.league if m else "FIFA World Cup"
        cutoff      = frozen["kickoff_at"] if "kickoff_at" in frozen else (m.match_date if m else None)
        # We don't have kickoff_at in frozen dict — use match_date from DB
        if m and m.match_date:
            cutoff = m.match_date
        home_form = _tournament_form_asof(db, frozen["fixture"].split(" vs ")[0],
                                          competition, cutoff, frozen["match_id"])
        away_form = _tournament_form_asof(db, frozen["fixture"].split(" vs ")[1],
                                          competition, cutoff, frozen["match_id"])
        form_tags = _tournament_form_tags(home_form, away_form, market, sel)
        diag_tags += form_tags

        # Suggested shape
        if dog_signal and dog_not_lose and not dog_win:
            suggested = "X2_PROXY_OR_WATCH_ONLY"
            verdict   = "MARKET_SHAPE_TOO_AGGRESSIVE"
        elif blowout_loss and market == "over_under":
            suggested = "HIGHER_TOTAL_GATE_OR_WATCH_ONLY"
            verdict   = "UNDER_BLOWOUT_RISK_DETECTED"
        else:
            suggested = "WATCH_ONLY"
            verdict   = "INSUFFICIENT_EVIDENCE"

        out.append({
            "fixture":               frozen["fixture"],
            "match_id":              frozen["match_id"],
            "original_market":       market,
            "original_selection":    sel,
            "original_result":       frozen["original_result"],
            "actual_score":          frozen["actual_score"],
            "actual_result":         actual_res,
            "total_goals":           total_goals,
            "lambda_home":           lam_home,
            "lambda_away":           lam_away,
            "lambda_total":          lam_total,
            "raw_odds":              odds,
            "edge":                  edge,
            "model_prob":            model_prob,
            "devig_implied":         implied,
            "dog_ml_signal":         dog_signal,
            "dog_not_lose":          dog_not_lose,
            "dog_draw_only":         dog_draw,
            "dog_ml_win":            dog_win,
            "favorite_fade_success": fade_success,
            "blowout_loss":          blowout_loss,
            "diagnostic_tags":       diag_tags,
            "suggested_shape":       suggested,
            "diagnostic_verdict":    verdict,
            "tournament_form": {
                "home": home_form,
                "away": away_form,
                "form_tags": form_tags,
            },
        })
    return out


# ── Verdict ───────────────────────────────────────────────────────────────────

def _compute_verdict(dog: dict, fade: dict, under: dict, frozen: list[dict]) -> dict:
    dog_issue   = (
        dog.get("dog_ml_signal_count", 0) > 0
        and dog.get("dog_not_lose_rate") is not None
        and dog.get("dog_ml_win_rate") is not None
        and dog["dog_not_lose_rate"] > dog["dog_ml_win_rate"] + 0.10
    ) or any(
        f["dog_ml_signal"] and f["dog_not_lose"] and not f["dog_ml_win"]
        for f in frozen
    )

    blowout_issue = (
        under.get("blowout_loss_rate") is not None
        and under["blowout_loss_rate"] > 0.25
    ) or any(f["blowout_loss"] for f in frozen)

    return {
        "dog_ml_shape_issue_detected":  dog_issue,
        "under_blowout_risk_detected":  blowout_issue,
        "recommended_guard":            "WATCH_ONLY",
        "recommended_next_phase":       "WATCH_ONLY_SAMPLE_COLLECTION_WITH_MARKET_SHAPE_TAGS",
        "reason": (
            "4 initial forward losses suggest market-shape issue, but sample is "
            "insufficient for hard guard. Accumulate ≥20 forward samples with "
            "diagnostic tags before proposing X2/draw-aware shape change."
        ),
    }


# ── Main run function ─────────────────────────────────────────────────────────

def run(
    candidate_contract:  str = _CANDIDATE_CONTRACT_ID,
    competition_scope:   str = _COMPETITION_SCOPE,
    odds_bookmaker:      str = _BOOKMAKER,
    min_ended_matches:   int = _MIN_ENDED,
    output_json:         Optional[str] = None,
) -> dict:
    """
    Load shadow candidate evidence, compute market-shape diagnostics.
    No DB writes. No LLM. No calibration. No production activation.
    """
    from backend.models.database import SessionLocal, GraphShadowCandidateEvidence
    from backend.core.prediction.model_family_contract import get_model_family_contract
    from backend.core.prediction.model_scope_router import resolve_model_scope_by_competition

    # Verify candidate contract
    contract = get_model_family_contract("national_team_v1")
    assert contract["uses_llm"] is False, "GUARDRAIL: uses_llm must be False"

    # Verify scope
    scope_result = resolve_model_scope_by_competition(competition_scope or "FIFA World Cup")
    assert scope_result["model_scope"] in ("national_team", "UNKNOWN_SCOPE_BLOCKED"), (
        f"SCOPE_GUARD: expected national_team, got {scope_result['model_scope']}"
    )

    db = SessionLocal()
    try:
        raw_rows = (
            db.query(GraphShadowCandidateEvidence)
            .filter(
                GraphShadowCandidateEvidence.candidate_id == candidate_contract,
                GraphShadowCandidateEvidence.competition_scope == competition_scope,
                GraphShadowCandidateEvidence.bookmaker == odds_bookmaker,
                GraphShadowCandidateEvidence.excluded_from_metrics.is_(False),
            )
            .order_by(GraphShadowCandidateEvidence.kickoff_at.asc())
            .all()
        )

        rows: list[dict] = []
        for r in raw_rows:
            rows.append({
                "id":                   r.id,
                "match_id":             r.match_id,
                "fixture":              r.fixture,
                "market":               r.market,
                "selection":            r.selection,
                "line":                 r.line,
                "raw_odds":             r.raw_odds,
                "devig_implied_prob":   r.devig_implied_prob,
                "model_prob":           r.model_prob,
                "edge":                 r.edge,
                "lambda_home":          r.lambda_home,
                "lambda_away":          r.lambda_away,
                "lambda_total":         r.lambda_total,
                "actual_result":        r.actual_result,
                "market_result":        r.market_result,
                "settlement_status":    r.settlement_status,
                "competition_scope":    r.competition_scope,
                "home_score":           None,   # filled from Match below
                "away_score":           None,
            })

        # Enrich with match scores for blowout detection
        from backend.models.database import Match as MatchModel
        match_ids = {r["match_id"] for r in rows}
        matches_by_id = {
            m.id: m
            for m in db.query(MatchModel).filter(MatchModel.id.in_(match_ids)).all()
        }
        for r in rows:
            m = matches_by_id.get(r["match_id"])
            if m:
                r["home_score"] = m.home_score
                r["away_score"] = m.away_score

        # Frozen candidate context
        frozen_context = _frozen_candidate_context(db)

    finally:
        db.close()

    # ── Diagnostics ───────────────────────────────────────────────────────────
    dog_shape   = _dog_ml_shape(rows)
    fav_fade    = _favorite_fade(rows)
    under_shape = _under_25_shape(rows)
    verdict     = _compute_verdict(dog_shape, fav_fade, under_shape, frozen_context)

    # Tag all rows
    tagged_rows = []
    for r in rows:
        t = compute_tags(r)
        if t:
            tagged_rows.append({"fixture": r["fixture"], "market": r["market"],
                                 "selection": r["selection"], "tags": t})

    out: dict = {
        "tool":                     "audit_nt_v1_market_shape",
        "candidate_contract":       candidate_contract,
        "competition_scope":        competition_scope,
        "odds_bookmaker":           odds_bookmaker,
        "total_evidence_rows":      len(rows),
        "min_ended_matches_for_blowout_claim": min_ended_matches,

        # Section A: dog ML
        "dog_ml_shape":             dog_shape,

        # Section B: favorite fade
        "favorite_fade":            fav_fade,

        # Section C: Under 2.5
        "under_25_shape":           under_shape,

        # Section D: frozen candidate context (4 Phase-33 rows)
        "frozen_candidate_market_shape_context": frozen_context,

        # Section E: tagged evidence rows
        "tagged_evidence_rows":     tagged_rows,

        # Section F: verdict
        "market_shape_verdict":     verdict,

        # Guardrail attestation
        "production_write":         False,
        "used_for_final_prediction": False,
        "match_best_bet_updated":   False,
        "candidate_contract_mutated": False,
        "market_selection_changed": False,
        "llm_guardrail": {
            "uses_llm":     False,
            "llm_call_count": 0,
            "status":       "OK_NO_LLM",
        },
        "calibration_fitted":       False,
        "auto_bet_placed":          False,
    }

    if output_json:
        import json
        from pathlib import Path
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[market-shape-audit] written → {output_json}")

    return out


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    import json
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="NT V1 Market-Shape Diagnostic (Phase 35)")
    ap.add_argument("--candidate-contract", default=_CANDIDATE_CONTRACT_ID)
    ap.add_argument("--competition-scope",  default=_COMPETITION_SCOPE)
    ap.add_argument("--odds-bookmaker",     default=_BOOKMAKER)
    ap.add_argument("--min-ended-matches",  type=int, default=_MIN_ENDED)
    ap.add_argument("--output-json",        default=None)
    ap.add_argument("--quiet",              action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(
        candidate_contract=args.candidate_contract,
        competition_scope=args.competition_scope,
        odds_bookmaker=args.odds_bookmaker,
        min_ended_matches=args.min_ended_matches,
        output_json=args.output_json,
    )
    if not args.quiet:
        print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
