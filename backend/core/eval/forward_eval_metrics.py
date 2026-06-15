"""
Evaluation metrics for ForwardEvalSnapshot rows.

Computes per-snapshot and comparative metrics:
  - Log loss (1x2 / O/U)
  - Brier score
  - Hit rate (did production pick win?)
  - Lambda delta (candidate vs production)
  - Confidence delta
  - Outlier cases

Main entry points:
  evaluate_finished_snapshots(db)     — fill eval columns on finished matches
  get_forward_eval_summary(db, ...)   — aggregate report: production vs candidate
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

_EPS = 1e-7   # clip probabilities away from 0/1 for log loss


# ── Core metric helpers ───────────────────────────────────────────────────────

def _clip(p: float | None) -> float | None:
    if p is None:
        return None
    return max(_EPS, min(1 - _EPS, p))


def log_loss_1x2(
    prob_home: float | None,
    prob_draw: float | None,
    prob_away: float | None,
    outcome: str,   # "home_win" | "draw" | "away_win"
) -> float | None:
    """Multi-class cross-entropy log loss for 1x2 outcome."""
    p_h = _clip(prob_home)
    p_d = _clip(prob_draw)
    p_a = _clip(prob_away)
    if any(p is None for p in [p_h, p_d, p_a]):
        return None
    if outcome == "home_win":
        return -math.log(p_h)
    if outcome == "draw":
        return -math.log(p_d)
    if outcome == "away_win":
        return -math.log(p_a)
    return None


def brier_1x2(
    prob_home: float | None,
    prob_draw: float | None,
    prob_away: float | None,
    outcome: str,
) -> float | None:
    """Brier score for 1x2 (sum of squared errors across 3 outcomes)."""
    p_h = _clip(prob_home)
    p_d = _clip(prob_draw)
    p_a = _clip(prob_away)
    if any(p is None for p in [p_h, p_d, p_a]):
        return None
    y_h = 1.0 if outcome == "home_win" else 0.0
    y_d = 1.0 if outcome == "draw"     else 0.0
    y_a = 1.0 if outcome == "away_win" else 0.0
    return (p_h - y_h) ** 2 + (p_d - y_d) ** 2 + (p_a - y_a) ** 2


def hit_1x2(pick: str | None, outcome: str) -> bool | None:
    """Did the production 1x2 pick match the actual outcome?"""
    if not pick:
        return None
    pick_l = pick.lower()
    if pick_l in ("home", "1"):
        return outcome == "home_win"
    if pick_l in ("draw", "x"):
        return outcome == "draw"
    if pick_l in ("away", "2"):
        return outcome == "away_win"
    return None


def _outcome_from_goals(home_g: int | None, away_g: int | None) -> str | None:
    """Convert scoreline → home_win/draw/away_win."""
    if home_g is None or away_g is None:
        return None
    if home_g > away_g:
        return "home_win"
    if home_g == away_g:
        return "draw"
    return "away_win"


def log_loss_ou(
    prob_over25: float | None,
    pick_ou: str | None,
    home_g: int | None,
    away_g: int | None,
) -> float | None:
    """Log loss for over/under 2.5 pick."""
    if prob_over25 is None or home_g is None or away_g is None:
        return None
    total = home_g + away_g
    actual_over = total > 2.5
    p_pick = _clip(prob_over25) if actual_over else _clip(1 - prob_over25)
    return -math.log(p_pick) if p_pick else None


def brier_ou(
    prob_over25: float | None,
    home_g: int | None,
    away_g: int | None,
) -> float | None:
    """Brier score for over 2.5."""
    if prob_over25 is None or home_g is None or away_g is None:
        return None
    total = home_g + away_g
    y = 1.0 if total > 2.5 else 0.0
    p = _clip(prob_over25)
    return (p - y) ** 2


# ── DB-level evaluation ───────────────────────────────────────────────────────

def evaluate_finished_snapshots(db: Any, lookback_days: int = 180) -> dict:
    """
    Fill log_loss / brier / hit_* columns for all un-evaluated snapshots
    whose match is finished. Called from endpoint or manually.

    Returns: {"evaluated": n, "skipped": n, "errors": [str, ...]}.
    """
    from backend.models.database import ForwardEvalSnapshot, Match

    cutoff = datetime.utcnow() - timedelta(days=lookback_days)
    snaps = (
        db.query(ForwardEvalSnapshot)
          .filter(
              ForwardEvalSnapshot.evaluated_at.is_(None),
              ForwardEvalSnapshot.computed_at >= cutoff,
          )
          .all()
    )

    evaluated = 0
    skipped   = 0
    errors: list[str] = []

    for snap in snaps:
        match = db.query(Match).filter(Match.id == snap.match_id).first()
        if match is None or match.status != "finished":
            skipped += 1
            continue

        home_g = match.home_score
        away_g = match.away_score
        if home_g is None or away_g is None:
            skipped += 1
            continue

        outcome = _outcome_from_goals(home_g, away_g)
        if outcome is None:
            skipped += 1
            continue

        try:
            snap.outcome_home_goals = home_g
            snap.outcome_away_goals = away_g
            snap.outcome_result     = outcome

            snap.log_loss_1x2 = log_loss_1x2(
                snap.prob_home, snap.prob_draw, snap.prob_away, outcome
            )
            snap.brier_1x2 = brier_1x2(
                snap.prob_home, snap.prob_draw, snap.prob_away, outcome
            )
            snap.hit_1x2 = hit_1x2(snap.pick_1x2, outcome)
            snap.log_loss_ou = log_loss_ou(
                snap.prob_over25, snap.pick_ou, home_g, away_g
            )
            snap.brier_ou = brier_ou(snap.prob_over25, home_g, away_g)
            snap.hit_ou   = _hit_ou(snap.pick_ou, home_g, away_g)

            snap.evaluated_at = datetime.utcnow()
            evaluated += 1
        except Exception as exc:
            errors.append(f"snap {snap.id}: {exc}")

    db.commit()
    return {"evaluated": evaluated, "skipped": skipped, "errors": errors}


def _hit_ou(pick_ou: str | None, home_g: int | None, away_g: int | None) -> bool | None:
    if not pick_ou or home_g is None or away_g is None:
        return None
    total = home_g + away_g
    pick_l = pick_ou.lower()
    # pick like "Over 2.5" or "Under 2.5"
    direction = "over" if "over" in pick_l else ("under" if "under" in pick_l else None)
    if direction is None:
        return None
    try:
        line = float(pick_l.replace("over", "").replace("under", "").strip())
    except ValueError:
        return None
    return (total > line) if direction == "over" else (total < line)


# ── Summary report ────────────────────────────────────────────────────────────

def _mean_nonnull(vals: list) -> float | None:
    nums = [v for v in vals if v is not None]
    return sum(nums) / len(nums) if nums else None


def _pct_true(vals: list) -> float | None:
    bools = [v for v in vals if v is not None]
    return sum(1 for v in bools if v) / len(bools) * 100 if bools else None


def get_forward_eval_summary(
    db: Any,
    lookback_days: int = 90,
    min_valid_samples: int = 5,
    validity_filter: str = "FORWARD_VALID_WHOSCORED_CANDIDATE",
) -> dict:
    """
    Aggregate comparison: production_current vs whoscored_candidate.

    Filters:
      - validity_label matches validity_filter (for candidate; production uses
        FORWARD_VALID_PRODUCTION)
      - evaluated_at is not None (match finished + metrics computed)
      - computed_at >= cutoff (lookback_days)

    Returns summary dict with per-snapshot-type metrics + delta analysis + outlier cases.
    """
    from backend.models.database import ForwardEvalSnapshot

    cutoff = datetime.utcnow() - timedelta(days=lookback_days)

    def _load(snap_type: str, validity: str) -> list:
        return (
            db.query(ForwardEvalSnapshot)
              .filter(
                  ForwardEvalSnapshot.snapshot_type == snap_type,
                  ForwardEvalSnapshot.validity_label == validity,
                  ForwardEvalSnapshot.evaluated_at.isnot(None),
                  ForwardEvalSnapshot.computed_at >= cutoff,
              )
              .all()
        )

    prod_rows = _load("production_current", "FORWARD_VALID_PRODUCTION")
    cand_rows = _load("whoscored_candidate", validity_filter)

    def _metrics(rows: list) -> dict:
        return {
            "n":                len(rows),
            "log_loss_1x2":     _mean_nonnull([r.log_loss_1x2 for r in rows]),
            "brier_1x2":        _mean_nonnull([r.brier_1x2    for r in rows]),
            "hit_rate_1x2_pct": _pct_true([r.hit_1x2 for r in rows]),
            "log_loss_ou":      _mean_nonnull([r.log_loss_ou   for r in rows]),
            "brier_ou":         _mean_nonnull([r.brier_ou      for r in rows]),
            "hit_rate_ou_pct":  _pct_true([r.hit_ou  for r in rows]),
            "mean_conf_1x2":    _mean_nonnull([r.conf_1x2      for r in rows]),
            "mean_lambda_home": _mean_nonnull([r.lambda_home    for r in rows]),
            "mean_lambda_away": _mean_nonnull([r.lambda_away    for r in rows]),
        }

    prod_metrics = _metrics(prod_rows)
    cand_metrics = _metrics(cand_rows)

    # Paired delta analysis (same match_id)
    prod_by_match = {r.match_id: r for r in prod_rows}
    cand_by_match = {r.match_id: r for r in cand_rows}
    common_ids = set(prod_by_match) & set(cand_by_match)

    delta_ll_1x2: list[float] = []
    delta_brier:  list[float] = []
    delta_lambda: list[float] = []   # cand_lambda_home − prod_lambda_home
    outliers: list[dict] = []

    for mid in sorted(common_ids):
        p = prod_by_match[mid]
        c = cand_by_match[mid]

        if p.log_loss_1x2 is not None and c.log_loss_1x2 is not None:
            delta = c.log_loss_1x2 - p.log_loss_1x2   # <0 = candidate better
            delta_ll_1x2.append(delta)
            if abs(delta) > 0.5:
                outliers.append({
                    "match_id":    mid,
                    "outcome":     c.outcome_result,
                    "delta_ll":    round(delta, 4),
                    "prod_ll":     round(p.log_loss_1x2, 4),
                    "cand_ll":     round(c.log_loss_1x2, 4),
                    "prod_probs":  _fmt_probs(p),
                    "cand_probs":  _fmt_probs(c),
                    "ws_home":     c.ws_shots_home,
                    "ws_away":     c.ws_shots_away,
                })

        if p.brier_1x2 is not None and c.brier_1x2 is not None:
            delta_brier.append(c.brier_1x2 - p.brier_1x2)

        if p.lambda_home is not None and c.lambda_home is not None:
            delta_lambda.append(c.lambda_home - p.lambda_home)

    # Validity labels breakdown
    all_cand = (
        db.query(ForwardEvalSnapshot)
          .filter(
              ForwardEvalSnapshot.snapshot_type == "whoscored_candidate",
              ForwardEvalSnapshot.computed_at >= cutoff,
          )
          .all()
    )
    validity_counts: dict[str, int] = {}
    for r in all_cand:
        lbl = r.validity_label or "UNKNOWN"
        validity_counts[lbl] = validity_counts.get(lbl, 0) + 1

    enough_data = len(common_ids) >= min_valid_samples

    return {
        "lookback_days":    lookback_days,
        "n_paired_matches": len(common_ids),
        "enough_data":      enough_data,
        "recommendation":   (
            "HOLD — insufficient forward eval sample" if not enough_data
            else _eval_recommendation(delta_ll_1x2, delta_brier, len(common_ids))
        ),
        "production_current": prod_metrics,
        "whoscored_candidate": cand_metrics,
        "paired_delta": {
            "n_pairs":                 len(common_ids),
            "mean_delta_log_loss_1x2": _mean_nonnull(delta_ll_1x2),
            "mean_delta_brier_1x2":    _mean_nonnull(delta_brier),
            "mean_delta_lambda_home":  _mean_nonnull(delta_lambda),
            "candidate_better_pct":    (
                sum(1 for d in delta_ll_1x2 if d < 0) / len(delta_ll_1x2) * 100
                if delta_ll_1x2 else None
            ),
        },
        "validity_label_breakdown": validity_counts,
        "outlier_cases": outliers[:20],
    }


def _fmt_probs(snap: Any) -> dict:
    return {
        "home": round(snap.prob_home, 3) if snap.prob_home else None,
        "draw": round(snap.prob_draw, 3) if snap.prob_draw else None,
        "away": round(snap.prob_away, 3) if snap.prob_away else None,
    }


def _eval_recommendation(
    delta_ll: list[float],
    delta_brier: list[float],
    n: int,
) -> str:
    """
    Gate recommendation: PROMOTE if candidate consistently better.
    Criteria (must clear all):
      - mean_delta_ll < −0.02 (candidate log loss lower = better)
      - mean_delta_brier < −0.01
      - candidate_better_pct > 55%
      - n >= 50
    """
    mean_ll    = _mean_nonnull(delta_ll)
    mean_brier = _mean_nonnull(delta_brier)
    better_pct = (
        sum(1 for d in delta_ll if d < 0) / len(delta_ll) * 100 if delta_ll else 0
    )

    criteria = {
        "log_loss_improvement": mean_ll is not None and mean_ll < -0.02,
        "brier_improvement":    mean_brier is not None and mean_brier < -0.01,
        "candidate_better_pct": better_pct > 55,
        "n_sufficient":         n >= 50,
    }
    failed = [k for k, v in criteria.items() if not v]
    if not failed:
        return "READY_TO_PROMOTE — all eval gates cleared; set WHOSCORED_PRODUCTION_WIRE_ENABLED=true"
    return f"HOLD — gates not cleared: {failed}"
