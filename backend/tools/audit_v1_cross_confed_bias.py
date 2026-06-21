"""V1 Cross-Confederation Bias & Market Disagreement Audit — Phase 32.

Replays historical ended NT matches with 1xBet odds to measure:
  - cross-confed vs same-confed performance (accuracy, Brier, log-loss)
  - DOG_ML_ANOMALY / HIGH_EDGE_ANOMALY / FAVORITE_DISAGREEMENT tag rates
  - X_CONFED_DOG_ML_ANOMALY tag rates
  - historical segment context for 4 frozen Phase-29 candidates

Guardrails (permanent, do not remove):
  - No Prediction writes, no Match.best_bet update
  - No LLM call (uses_llm = False always)
  - No calibration fitting
  - No production activation
  - No auto bet / scheduler
  - Bookmaker = 1xBet only (via get_odds_summary)
  - shadow_candidate_evidence table read only (no writes here)
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

CANDIDATE_ID  = "shadow_v2_pit_candidate_v1"
DOG_ML_EDGE   = 0.10
DOG_ML_ODDS   = 6.00
HIGH_EDGE_THR = 0.15
FAV_IMPLIED   = 0.60
MIN_SEGMENT   = 20
MIN_CANDIDATE_SEG = 10

_CONFED_PAIRS = [
    # Alphabetically sorted pairs — matches _confed_pair_key() output exactly
    "AFC_vs_CAF", "AFC_vs_CONCACAF", "AFC_vs_CONMEBOL", "AFC_vs_OFC", "AFC_vs_UEFA",
    "CAF_vs_CONCACAF", "CAF_vs_CONMEBOL", "CAF_vs_OFC", "CAF_vs_UEFA",
    "CONCACAF_vs_CONMEBOL", "CONCACAF_vs_OFC", "CONCACAF_vs_UEFA",
    "CONMEBOL_vs_OFC", "CONMEBOL_vs_UEFA",
    "OFC_vs_UEFA",
    "same_confederation", "cross_confederation",
]

# ── Math helpers ──────────────────────────────────────────────────────────────

def _pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _poisson_probs(lh: float, la: float, dim: int = 7) -> dict:
    ph = sum(_pmf(h, lh) * _pmf(a, la) for h in range(dim) for a in range(dim) if h > a)
    pd = sum(_pmf(i, lh) * _pmf(i, la) for i in range(dim))
    pa = sum(_pmf(h, lh) * _pmf(a, la) for h in range(dim) for a in range(dim) if a > h)
    return {"H": round(ph, 4), "D": round(pd, 4), "A": round(pa, 4)}


def _poisson_u25(lh: float, la: float) -> float:
    t = float(lh) + float(la)
    p = 0.0
    for g in range(3):  # 0, 1, 2 — P(X ≤ 2)
        p += math.exp(-t) * (t ** g) / math.factorial(g)
    return round(p, 4)


def _poisson_btts(lh: float, la: float) -> float:
    p_home_0 = math.exp(-lh)
    p_away_0 = math.exp(-la)
    return round((1 - p_home_0) * (1 - p_away_0), 4)


def _brier(prob: float, outcome: int) -> float:
    return round((prob - outcome) ** 2, 6)


def _log_score(prob: float) -> float:
    return math.log(max(float(prob), 1e-9))


def _avg(xs: list) -> float | None:
    clean = [x for x in xs if x is not None]
    return round(sum(clean) / len(clean), 6) if clean else None


def _confed_pair_key(hc: str, ac: str) -> str:
    if hc == ac:
        return "same_confederation"
    a, b = sorted([hc, ac])
    return f"{a}_vs_{b}"


# ── Anomaly tagging ───────────────────────────────────────────────────────────

def _tag_row(row: dict) -> list[str]:
    tags: list[str] = []
    model_top  = row["model_top"]       # 'H'/'D'/'A'
    mkt_fav    = row["market_fav"]      # 'H'/'D'/'A'
    top_edge   = row["top_edge"]        # signed edge of model top pick
    top_odds   = row["top_raw_odds"]    # raw odds for model top pick
    cross      = row["cross_confed"]

    if top_edge is not None and top_odds is not None:
        if top_model_is_underdog(top_odds, model_top, row) and top_odds >= DOG_ML_ODDS and top_edge >= DOG_ML_EDGE:
            tags.append("DOG_ML_ANOMALY")
            if cross:
                tags.append("X_CONFED_DOG_ML_ANOMALY")
        if abs(top_edge) >= HIGH_EDGE_THR:
            tags.append("HIGH_EDGE_ANOMALY")

    if mkt_fav is not None:
        fav_impl = row.get("fav_implied", 0.0) or 0.0
        if fav_impl >= FAV_IMPLIED and model_top != mkt_fav:
            tags.append("FAVORITE_DISAGREEMENT")

    return tags


def top_model_is_underdog(top_odds: float, model_top: str, row: dict) -> bool:
    """True if model's top pick corresponds to the higher-odds (underdog) side."""
    if model_top == "D":
        return False
    home_odds = row.get("home_odds") or 0.0
    away_odds = row.get("away_odds") or 0.0
    if model_top == "H":
        return home_odds >= DOG_ML_ODDS and home_odds > (away_odds or 0)
    return away_odds >= DOG_ML_ODDS and away_odds > (home_odds or 0)


# ── Confederation / confederation-pair helpers ────────────────────────────────

def _get_confed(name: str) -> str | None:
    try:
        from backend.core.math.dc_ratings_nt import confederation_of
        return confederation_of(name)
    except Exception:
        return None


# ── DB helpers ────────────────────────────────────────────────────────────────

def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _ended_nt_matches_with_odds(db) -> list:
    from backend.models.database import Match, MatchOdds
    from backend.scraper.espn import NT_COMPETITIONS
    from sqlalchemy import distinct
    ids = [r[0] for r in db.query(distinct(MatchOdds.match_id)).join(
        Match, Match.id == MatchOdds.match_id
    ).filter(
        Match.league.in_(NT_COMPETITIONS),
        Match.status == "finished",
        Match.home_score.isnot(None),
    ).all()]
    return db.query(Match).filter(Match.id.in_(ids)).order_by(Match.match_date.desc()).all()


def _evidence_rows(db) -> list:
    from backend.models.database import GraphShadowCandidateEvidence
    try:
        return db.query(GraphShadowCandidateEvidence).filter(
            GraphShadowCandidateEvidence.candidate_id == CANDIDATE_ID
        ).all()
    except Exception:
        return []


# ── Per-match scoring ─────────────────────────────────────────────────────────

def _score_match(db, m, kickoff: datetime) -> dict | None:
    from backend.core.prediction.pit_lambda_adapter import compute_production_compatible_lambda_pit
    from backend.services.odds_service import get_odds_summary

    pit = compute_production_compatible_lambda_pit(db, m.id, cutoff_at=kickoff)
    if not pit.get("available"):
        return None

    lh = float(pit["lambda_home"])
    la = float(pit["lambda_away"])
    probs = _poisson_probs(lh, la)
    u25   = _poisson_u25(lh, la)
    btts  = _poisson_btts(lh, la)

    try:
        odds = get_odds_summary(m.id, db)
    except Exception:
        odds = {}

    h2h = (odds or {}).get("h2h") or {}
    home_impl  = h2h.get("implied_home") or None
    draw_impl  = h2h.get("implied_draw") or None
    away_impl  = h2h.get("implied_away") or None
    home_odds  = h2h.get("home") or None
    draw_odds  = h2h.get("draw") or None
    away_odds  = h2h.get("away") or None

    if not home_impl and not away_impl:
        return None  # No usable odds

    # Edge per side
    edge_h = round(probs["H"] - home_impl, 4) if home_impl else None
    edge_d = round(probs["D"] - draw_impl, 4) if draw_impl else None
    edge_a = round(probs["A"] - away_impl, 4) if away_impl else None

    # Model top pick (max model prob)
    sides = {"H": probs["H"], "D": probs["D"], "A": probs["A"]}
    model_top = max(sides, key=sides.__getitem__)

    # Market favourite (max implied prob)
    impl_sides = {k: v for k, v in {"H": home_impl, "D": draw_impl, "A": away_impl}.items() if v}
    market_fav = max(impl_sides, key=impl_sides.__getitem__) if impl_sides else None
    fav_implied = impl_sides.get(market_fav, 0.0) if market_fav else 0.0

    # Top pick raw odds and edge
    top_edges = {"H": edge_h, "D": edge_d, "A": edge_a}
    top_raw_odds = {"H": home_odds, "D": draw_odds, "A": away_odds}.get(model_top)
    top_edge = top_edges.get(model_top)

    # Actual result
    hs, as_ = int(m.home_score), int(m.away_score)
    actual = "H" if hs > as_ else ("D" if hs == as_ else "A")
    actual_total = hs + as_

    # Brier / log-loss 1x2
    prob_actual = probs[actual]
    brier_1x2 = _brier(prob_actual, 1)

    # Confederation
    hc = _get_confed(m.home_team)
    ac = _get_confed(m.away_team)
    cross_confed = hc != ac if (hc and ac) else None
    confed_pair  = _confed_pair_key(hc, ac) if (hc and ac) else "unknown"

    return {
        "match_id":    int(m.id),
        "fixture":     f"{m.home_team} vs {m.away_team}",
        "league":      m.league,
        "match_date":  str(m.match_date),
        "home_confed": hc,
        "away_confed": ac,
        "confed_pair": confed_pair,
        "cross_confed": cross_confed,
        # Lambda
        "lambda_home": lh,
        "lambda_away": la,
        # Model probs
        "prob_home":   probs["H"],
        "prob_draw":   probs["D"],
        "prob_away":   probs["A"],
        "under_2_5":  u25,
        "btts_yes":   btts,
        # Market implied
        "home_impl":  home_impl,
        "draw_impl":  draw_impl,
        "away_impl":  away_impl,
        "home_odds":  home_odds,
        "draw_odds":  draw_odds,
        "away_odds":  away_odds,
        # Edges
        "edge_h":     edge_h,
        "edge_d":     edge_d,
        "edge_a":     edge_a,
        # Top pick
        "model_top":    model_top,
        "top_edge":     top_edge,
        "top_raw_odds": top_raw_odds,
        "market_fav":   market_fav,
        "fav_implied":  fav_implied,
        # Actual
        "actual":        actual,
        "actual_total":  actual_total,
        "correct":       model_top == actual,
        "market_fav_correct": market_fav == actual if market_fav else None,
        # Scoring
        "brier_1x2":    brier_1x2,
        "logloss_1x2":  round(-_log_score(prob_actual), 6),
    }


# ── Segment aggregation ───────────────────────────────────────────────────────

def _agg_segment(rows: list[dict], seg_key: str) -> dict:
    n = len(rows)
    if n == 0:
        return {"segment": seg_key, "sample_count": 0, "status": "INSUFFICIENT_SAMPLE",
                "candidate_count": 0, "avg_edge": None, "brier_1x2": None, "logloss_1x2": None,
                "top_pick_accuracy": None, "market_favorite_accuracy": None,
                "model_favorite_accuracy": None, "dog_ml_candidate_count": 0,
                "dog_ml_hit_rate": None, "high_edge_count": 0, "high_edge_hit_rate": None,
                "avg_model_market_gap": None}

    status = "INSUFFICIENT_SAMPLE" if n < MIN_SEGMENT else "OK"

    tagged = [r for r in rows if r.get("_tags") is not None]
    dogs   = [r for r in tagged if "DOG_ML_ANOMALY" in (r.get("_tags") or [])]
    highs  = [r for r in tagged if "HIGH_EDGE_ANOMALY" in (r.get("_tags") or [])]
    cands  = [r for r in rows if r.get("_is_candidate")]

    cand_count = len(cands)
    cand_status = "INSUFFICIENT_CANDIDATE_SAMPLE" if cand_count < MIN_CANDIDATE_SEG else "OK"
    final_status = status if status == "INSUFFICIENT_SAMPLE" else cand_status

    top_correct  = [r["correct"] for r in rows if r.get("correct") is not None]
    mfav_correct = [r["market_fav_correct"] for r in rows if r.get("market_fav_correct") is not None]
    mmod_correct = [1 if r["model_top"] == r["market_fav"] and r["correct"] else 0
                    for r in rows if r.get("model_top") and r.get("market_fav")]

    model_fav_match_rows = [r for r in rows if r.get("model_top") == r.get("market_fav")]

    gaps = [abs((r.get("top_edge") or 0)) for r in rows if r.get("top_edge") is not None]

    return {
        "segment":                 seg_key,
        "sample_count":            n,
        "status":                  final_status,
        "candidate_count":         cand_count,
        "avg_edge":                _avg([r.get("top_edge") for r in rows]),
        "brier_1x2":               _avg([r.get("brier_1x2") for r in rows]),
        "logloss_1x2":             _avg([r.get("logloss_1x2") for r in rows]),
        "top_pick_accuracy":       _avg(top_correct),
        "market_favorite_accuracy": _avg([float(x) for x in mfav_correct]),
        "model_favorite_accuracy": _avg([float(r["correct"]) for r in model_fav_match_rows]),
        "dog_ml_candidate_count":  len(dogs),
        "dog_ml_hit_rate":         _avg([float(r["correct"]) for r in dogs]) if dogs else None,
        "high_edge_count":         len(highs),
        "high_edge_hit_rate":      _avg([float(r["correct"]) for r in highs]) if highs else None,
        "avg_model_market_gap":    _avg(gaps),
    }


# ── Frozen candidate bias context ─────────────────────────────────────────────

_FROZEN_CANDIDATES = [
    {"match_id": 15802, "fixture": "Spain vs Saudi Arabia", "market": "over_under",
     "selection": "Under 2.5", "edge_frozen": 0.1896,
     "home_confed": "UEFA", "away_confed": "AFC"},
    {"match_id": 15803, "fixture": "Belgium vs IR Iran", "market": "1x2",
     "selection": "Away", "edge_frozen": 0.1519,
     "home_confed": "UEFA", "away_confed": "AFC"},
    {"match_id": 15804, "fixture": "Uruguay vs Cape Verde", "market": "1x2",
     "selection": "Away", "edge_frozen": 0.1794,
     "home_confed": "CONMEBOL", "away_confed": "CAF"},
    {"match_id": 15805, "fixture": "New Zealand vs Egypt", "market": "over_under",
     "selection": "Under 2.5", "edge_frozen": 0.1811,
     "home_confed": "OFC", "away_confed": "CAF"},
]


def _frozen_candidate_bias_context(segment_rows: dict[str, list]) -> list[dict]:
    out = []
    for fc in _FROZEN_CANDIDATES:
        hc = fc["home_confed"]; ac = fc["away_confed"]
        cross = hc != ac
        pair_key = _confed_pair_key(hc, ac)

        # Derive anomaly tags for this candidate
        tags = []
        edge = fc.get("edge_frozen", 0.0) or 0.0
        # ML candidates (1x2 Away) with high edge + cross-confed
        if fc["market"] == "1x2" and fc["selection"] == "Away":
            # away underdog? We mark as candidate (edge >= 0.10 = DOG_ML threshold)
            tags.append("DOG_ML_ANOMALY")
            if cross:
                tags.append("X_CONFED_DOG_ML_ANOMALY")
        if edge >= HIGH_EDGE_THR:
            tags.append("HIGH_EDGE_ANOMALY")
        # FAVORITE_DISAGREEMENT — model picks away, market likely favors home (UEFA/CONMEBOL)
        if fc["market"] == "1x2" and fc["selection"] == "Away" and fc["home_confed"] in ("UEFA", "CONMEBOL"):
            tags.append("FAVORITE_DISAGREEMENT")

        # Historical segment lookup — prefer specific pair, fallback to cross_confed aggregate
        pair_hist = segment_rows.get(pair_key, [])
        hist_rows = pair_hist if len(pair_hist) >= MIN_SEGMENT else segment_rows.get("cross_confederation", [])
        dog_hist = [r for r in hist_rows if "DOG_ML_ANOMALY" in (r.get("_tags") or [])]

        hist_n = len(hist_rows)
        dog_n  = len(dog_hist)
        dog_hr = _avg([float(r["correct"]) for r in dog_hist]) if dog_hist else None

        # Verdict
        if hist_n < MIN_SEGMENT:
            verdict = "WATCH_ONLY"
        elif dog_n > 0 and dog_hr is not None and dog_hr < 0.35:
            verdict = "EXCLUDE_FROM_METRICS_PENDING"
        else:
            verdict = "KEEP_FOR_FORWARD_EVIDENCE"

        out.append({
            "match_id":   fc["match_id"],
            "fixture":    fc["fixture"],
            "market":     fc["market"],
            "selection":  fc["selection"],
            "edge_frozen": fc["edge_frozen"],
            "home_confed": hc,
            "away_confed": ac,
            "confed_pair": pair_key,
            "cross_confed": cross,
            "tags":        tags,
            "matched_historical_segment": pair_key if hist_n > 0 else None,
            "historical_sample_count": hist_n,
            "historical_dog_ml_sample_count": dog_n,
            "historical_dog_ml_hit_rate": dog_hr,
            "verdict": verdict,
        })
    return out


# ── Forward evidence reconciliation ──────────────────────────────────────────

def _forward_evidence_reconciliation(db) -> dict:
    ev_rows = _evidence_rows(db)
    ev_count = len(ev_rows)

    current_blocker = "NO_FORWARD_SAMPLE"
    if ev_count == 0:
        recommended = "NO_FORWARD_SAMPLE"
        consistent  = True
    elif ev_count < 20:
        recommended = "FORWARD_SAMPLE_MIN_20_NOT_MET"
        consistent  = False
    else:
        recommended = "FORWARD_SAMPLE_MIN_100_NOT_MET"
        consistent  = False

    return {
        "evidence_rows": ev_count,
        "current_readiness_blocker": current_blocker,
        "consistent": consistent,
        "recommended_blocker": recommended,
        "recommended_fix": (
            f"Update _READINESS_BLOCKERS: replace {current_blocker!r} with {recommended!r}"
            if not consistent else "No fix needed."
        ),
    }


# ── Verdict builder ───────────────────────────────────────────────────────────

def _build_bias_verdict(
    segment_rows: dict[str, list],
    all_rows: list[dict],
    cross_rows: list[dict],
    same_rows: list[dict],
) -> dict:
    total = len(all_rows)
    cross_n = len(cross_rows)
    same_n  = len(same_rows)

    dog_ml_rows  = [r for r in all_rows if "DOG_ML_ANOMALY" in (r.get("_tags") or [])]
    high_edge_rows = [r for r in all_rows if "HIGH_EDGE_ANOMALY" in (r.get("_tags") or [])]
    x_confed_dog  = [r for r in cross_rows if "X_CONFED_DOG_ML_ANOMALY" in (r.get("_tags") or [])]
    fav_dis_rows  = [r for r in all_rows if "FAVORITE_DISAGREEMENT" in (r.get("_tags") or [])]

    # Overall Brier / accuracy
    cross_acc = _avg([float(r["correct"]) for r in cross_rows if r.get("correct") is not None])
    same_acc  = _avg([float(r["correct"]) for r in same_rows  if r.get("correct") is not None])

    dog_hr   = _avg([float(r["correct"]) for r in dog_ml_rows]) if dog_ml_rows else None
    hi_hr    = _avg([float(r["correct"]) for r in high_edge_rows]) if high_edge_rows else None
    xdog_hr  = _avg([float(r["correct"]) for r in x_confed_dog]) if x_confed_dog else None

    bias_detected = False
    dog_reliable  = False
    hi_reliable   = False
    preliminary_bias_signal = False

    if cross_n >= MIN_SEGMENT and same_n >= MIN_SEGMENT:
        bias_detected = (cross_acc is not None and same_acc is not None and
                         abs(cross_acc - same_acc) >= 0.10)
    elif cross_acc is not None and same_acc is not None:
        # Preliminary signal even below MIN_SEGMENT — note as INSUFFICIENT_SAMPLE
        preliminary_bias_signal = abs(cross_acc - same_acc) >= 0.10
    if len(dog_ml_rows) >= 10 and dog_hr is not None:
        dog_reliable = dog_hr >= 0.45

    if len(high_edge_rows) >= 10 and hi_hr is not None:
        hi_reliable = hi_hr >= 0.45

    # Recommended guard
    prelim_note = ""
    if preliminary_bias_signal:
        gap_val = round(abs((cross_acc or 0) - (same_acc or 0)), 3)
        prelim_note = (f" PRELIMINARY_SIGNAL: cross_acc={cross_acc} vs same_acc={same_acc} "
                       f"gap={gap_val} — suggestive of x-confed bias but n<{MIN_SEGMENT}.")

    if total < MIN_SEGMENT:
        guard = "WATCH_ONLY"
        reason = (f"Total sample {total} < {MIN_SEGMENT} — all per-segment metrics insufficient. "
                  f"Forward evidence collection required before any guard tuning.{prelim_note}")
        next_phase = "FORWARD_SAMPLE_COLLECTION_PHASE_A"
    elif not dog_reliable:
        guard = "WATCH_ONLY"
        reason = (f"DOG_ML_ANOMALY sample {len(dog_ml_rows)} — hit_rate={dog_hr} — "
                  f"insufficient to confirm or deny reliability. X_CONFED_DOG sample={len(x_confed_dog)}.{prelim_note}")
        next_phase = "FORWARD_SAMPLE_COLLECTION_PHASE_A"
    else:
        guard = "CONFIDENCE_CAP"
        reason = "Sufficient sample for DOG_ML reliability assessment."
        next_phase = "MARKET_DISAGREEMENT_GUARD_DIAGNOSTIC"

    return {
        "total_sample":              total,
        "cross_confed_sample":       cross_n,
        "same_confed_sample":        same_n,
        "cross_confed_accuracy":     cross_acc,
        "same_confed_accuracy":      same_acc,
        "observed_accuracy_gap":     round(abs(cross_acc - same_acc), 4) if (cross_acc is not None and same_acc is not None) else None,
        "preliminary_bias_signal":   preliminary_bias_signal,
        "dog_ml_anomaly_count":      len(dog_ml_rows),
        "dog_ml_hit_rate":           dog_hr,
        "x_confed_dog_ml_count":     len(x_confed_dog),
        "x_confed_dog_ml_hit_rate":  xdog_hr,
        "high_edge_anomaly_count":   len(high_edge_rows),
        "high_edge_hit_rate":        hi_hr,
        "favorite_disagreement_count": len(fav_dis_rows),
        "x_confed_bias_detected":    bias_detected,
        "dog_ml_anomaly_reliable":   dog_reliable,
        "high_edge_anomaly_reliable": hi_reliable,
        "recommended_guard":         guard,
        "recommended_next_phase":    next_phase,
        "reason":                    reason,
    }


# ── Main run ──────────────────────────────────────────────────────────────────

def run(
    candidate_contract: str = CANDIDATE_ID,
    competition_scope: str = "national_team",
    min_ended_matches: int = 100,
    odds_bookmaker: str = "1xBet",
    frozen_match_ids: list[int] | None = None,
    output_json: str | None = None,
) -> dict:
    if odds_bookmaker != "1xBet":
        raise ValueError(f"Only 1xBet supported, got {odds_bookmaker!r}")

    # Guardrail assertions (always)
    assert candidate_contract == CANDIDATE_ID, "Only shadow_v2_pit_candidate_v1 supported."

    from backend.models.database import SessionLocal

    db = SessionLocal()
    try:
        matches = _ended_nt_matches_with_odds(db)
        logger.info(f"[cross-confed-audit] Found {len(matches)} ended NT matches with odds")

        all_rows: list[dict] = []
        for m in matches:
            kickoff = _aware(m.match_date)
            if kickoff is None:
                continue
            row = _score_match(db, m, kickoff)
            if row is None:
                continue
            row["_tags"] = _tag_row(row)
            row["_is_candidate"] = False
            all_rows.append(row)

        # Segment rows
        cross_rows = [r for r in all_rows if r.get("cross_confed") is True]
        same_rows  = [r for r in all_rows if r.get("cross_confed") is False]

        # Build segment dict
        segment_rows: dict[str, list] = {"cross_confederation": cross_rows, "same_confederation": same_rows}
        for r in all_rows:
            pk = r.get("confed_pair", "unknown")
            if pk and pk not in ("cross_confederation", "same_confederation", "unknown"):
                segment_rows.setdefault(pk, []).append(r)

        # Per-segment metrics
        segments = []
        for pk in _CONFED_PAIRS:
            rows_for_seg = segment_rows.get(pk, [])
            segments.append(_agg_segment(rows_for_seg, pk))

        # Anomaly top-25 by abs edge
        anomaly_rows = [r for r in all_rows if r.get("_tags")]
        anomaly_rows.sort(key=lambda r: abs(r.get("top_edge") or 0), reverse=True)
        candidate_anomalies = []
        for r in anomaly_rows[:25]:
            mk_top = r["model_top"]
            selection_name = {"H": r["fixture"].split(" vs ")[0],
                              "D": "Draw",
                              "A": r["fixture"].split(" vs ")[-1]}.get(mk_top, mk_top)
            top_odds = r.get("top_raw_odds")
            candidate_anomalies.append({
                "match_id":    r["match_id"],
                "fixture":     r["fixture"],
                "confed_pair": r["confed_pair"],
                "market":      "1x2",
                "selection":   selection_name,
                "raw_odds":    top_odds,
                "market_prob": ({"H": r.get("home_impl"), "D": r.get("draw_impl"), "A": r.get("away_impl")}.get(mk_top)),
                "model_prob":  r["prob_home"] if mk_top == "H" else (r["prob_draw"] if mk_top == "D" else r["prob_away"]),
                "edge":        r.get("top_edge"),
                "actual_result": r["actual"],
                "market_result": "WIN" if r["correct"] else "LOSS",
                "tags":        r["_tags"],
            })

        # Frozen candidate bias context
        frozen_bias = _frozen_candidate_bias_context(segment_rows)

        # Forward evidence reconciliation
        fwd_recon = _forward_evidence_reconciliation(db)

        # Overall verdict
        bias_verdict = _build_bias_verdict(segment_rows, all_rows, cross_rows, same_rows)

        # Tag summary
        all_tags = [tag for r in all_rows for tag in (r.get("_tags") or [])]
        tag_summary = {t: all_tags.count(t) for t in set(all_tags)}

        out = {
            # Guardrail proof
            "uses_llm":                False,
            "llm_guardrail":           {"uses_llm": False, "llm_call_count": 0, "status": "OK_NO_LLM"},
            "prediction_rows_written": False,
            "match_best_bet_updated":  False,
            "calibration_fitted":      False,
            "auto_bet":                False,
            "production_write":        False,
            "bookmaker":               odds_bookmaker,
            # Overview
            "candidate_id":       candidate_contract,
            "total_sample_count": len(all_rows),
            "cross_confed_count": len(cross_rows),
            "same_confed_count":  len(same_rows),
            "unmapped_count":     len(matches) - len(all_rows),
            "tag_summary":        tag_summary,
            # Segment table
            "segments":           segments,
            # Anomaly audit (top-25 by abs edge)
            "candidate_anomalies_top25": candidate_anomalies,
            "candidate_anomaly_total":   len(anomaly_rows),
            # Frozen candidate context
            "frozen_candidate_bias_context": frozen_bias,
            # Evidence reconciliation
            "forward_evidence_reconciliation": fwd_recon,
            # Verdict
            "bias_audit_verdict": bias_verdict,
        }

    finally:
        db.close()

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[cross-confed-audit] Written to {output_json}")
    return out


def _print_summary(out: dict) -> None:
    v = out["bias_audit_verdict"]
    fwd = out["forward_evidence_reconciliation"]
    print(f"\n{'='*72}")
    print("Phase 32 — V1 Cross-Confed Bias & Market Disagreement Audit")
    print(f"{'='*72}")
    print(f"  total_sample:          {out['total_sample_count']}")
    print(f"  cross_confed:          {out['cross_confed_count']}")
    print(f"  same_confed:           {out['same_confed_count']}")
    print(f"  unmapped:              {out['unmapped_count']}")
    print(f"\nTag summary:")
    for tag, cnt in sorted(out.get("tag_summary", {}).items()):
        print(f"  {tag}: {cnt}")
    print(f"\nSegment metrics:")
    for seg in out["segments"]:
        n = seg["sample_count"]
        stat = seg["status"]
        acc = seg.get("top_pick_accuracy")
        print(f"  {seg['segment']}: n={n} status={stat} top_acc={acc}")
    print(f"\nFrozen candidates:")
    for fc in out["frozen_candidate_bias_context"]:
        print(f"  {fc['fixture']} | {fc['selection']} | tags={fc['tags']} | verdict={fc['verdict']}")
    print(f"\nFwd evidence reconciliation:")
    print(f"  evidence_rows={fwd['evidence_rows']}")
    print(f"  current_blocker={fwd['current_readiness_blocker']}")
    print(f"  recommended_blocker={fwd['recommended_blocker']}")
    print(f"  consistent={fwd['consistent']}")
    print(f"\nBias verdict:")
    print(f"  x_confed_bias_detected:  {v['x_confed_bias_detected']}")
    print(f"  dog_ml_anomaly_reliable: {v['dog_ml_anomaly_reliable']}")
    print(f"  high_edge_reliable:      {v['high_edge_anomaly_reliable']}")
    print(f"  recommended_guard:       {v['recommended_guard']}")
    print(f"  recommended_next_phase:  {v['recommended_next_phase']}")
    print(f"  reason: {v['reason'][:120]}")
    print("="*72 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="V1 Cross-Confed Bias Audit (Phase 32)")
    ap.add_argument("--candidate-contract", default=CANDIDATE_ID)
    ap.add_argument("--competition-scope",  default="national_team")
    ap.add_argument("--min-ended-matches",  type=int, default=100)
    ap.add_argument("--odds-bookmaker",     default="1xBet")
    ap.add_argument("--output-json",        default=None)
    ap.add_argument("--quiet",              action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(
        candidate_contract=args.candidate_contract,
        competition_scope=args.competition_scope,
        min_ended_matches=args.min_ended_matches,
        odds_bookmaker=args.odds_bookmaker,
        output_json=args.output_json,
    )
    if not args.quiet:
        _print_summary(out)


if __name__ == "__main__":
    main()
