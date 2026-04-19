"""
Train/test split utilities.

Default cutoff: matches before (today - 180 days) = train set,
                matches from last 6 months = test set.

This is intentionally simple (time-based split) — no shuffling,
no k-fold, no leakage across the temporal boundary.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Default: last 6 months = test set
DEFAULT_LOOKBACK_DAYS = 180


def get_cutoff_date(lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> datetime:
    """Return the datetime that splits train (before) from test (after)."""
    return datetime.utcnow() - timedelta(days=lookback_days)


def get_train_test_split(
    db: Session,
    cutoff_date: datetime | None = None,
    prediction_type: str | None = None,
    league: str | None = None,
) -> tuple[list, list]:
    """
    Split AccuracyLog + Prediction + Match rows into train and test sets.

    Returns (train_rows, test_rows) where each row is a dict with:
        match_date, league, prediction_type, prediction_value,
        confidence, was_correct, model_pct (from Prediction.market_implied_prob if available)

    Rows with was_correct=None are excluded (not yet evaluated).
    """
    from backend.models.database import AccuracyLog, Prediction, Match

    query = (
        db.query(AccuracyLog, Prediction, Match)
        .join(Prediction, AccuracyLog.prediction_id == Prediction.id)
        .join(Match, Prediction.match_id == Match.id)
        .filter(
            AccuracyLog.was_correct.isnot(None),
            Match.match_date.isnot(None),
        )
    )

    if prediction_type:
        query = query.filter(Prediction.prediction_type == prediction_type)
    if league:
        query = query.filter(Match.league == league)

    rows = query.order_by(Match.match_date.asc()).all()

    if cutoff_date is None:
        cutoff_date = get_cutoff_date()

    train, test = [], []
    for al, pred, match in rows:
        row = {
            "match_id":        match.id,
            "match_date":      match.match_date,
            "league":          match.league,
            "home_team":       match.home_team,
            "away_team":       match.away_team,
            "home_score":      match.home_score,
            "away_score":      match.away_score,
            "prediction_type": pred.prediction_type,
            "prediction_value": pred.prediction_value,
            "confidence":      pred.confidence,
            "was_correct":     al.was_correct,
            "checked_at":      al.checked_at,
            # market_implied_prob stores bookmaker implied probability
            "implied_prob":    pred.market_implied_prob,
        }
        if match.match_date < cutoff_date:
            train.append(row)
        else:
            test.append(row)

    logger.info(
        f"[split] cutoff={cutoff_date.date()} "
        f"train={len(train)} test={len(test)} "
        f"(type={prediction_type or 'all'} league={league or 'all'})"
    )
    return train, test


def get_accuracy_from_rows(rows: list[dict]) -> dict:
    """
    Compute per-market accuracy from a list of rows (train or test).
    Returns dict keyed by prediction_type.
    """
    from collections import defaultdict

    buckets: dict[str, dict] = defaultdict(lambda: {"total": 0, "correct": 0})

    for row in rows:
        ptype = row["prediction_type"]
        buckets[ptype]["total"] += 1
        if row["was_correct"]:
            buckets[ptype]["correct"] += 1

    result = {}
    for ptype, counts in buckets.items():
        total   = counts["total"]
        correct = counts["correct"]
        acc     = round(correct / total, 3) if total > 0 else None
        # Brier score per market
        brier_samples = [
            (float(r["confidence"]), 1 if r["was_correct"] else 0)
            for r in rows
            if r["prediction_type"] == ptype and r.get("confidence") is not None
        ]
        brier_val = (
            round(sum((c - a) ** 2 for c, a in brier_samples) / len(brier_samples), 4)
            if brier_samples else None
        )
        result[ptype] = {
            "total":        total,
            "correct":      correct,
            "accuracy":     acc,
            "accuracy_pct": f"{acc * 100:.1f}%" if acc is not None else "N/A",
            "brier":        brier_val,
        }

    # Overall
    all_total   = sum(v["total"]   for v in buckets.values())
    all_correct = sum(v["correct"] for v in buckets.values())
    all_acc     = round(all_correct / all_total, 3) if all_total > 0 else None
    all_brier_samples = [
        (float(r["confidence"]), 1 if r["was_correct"] else 0)
        for r in rows if r.get("confidence") is not None
    ]
    all_brier = (
        round(sum((c - a) ** 2 for c, a in all_brier_samples) / len(all_brier_samples), 4)
        if all_brier_samples else None
    )
    result["_overall"] = {
        "total":        all_total,
        "correct":      all_correct,
        "accuracy":     all_acc,
        "accuracy_pct": f"{all_acc * 100:.1f}%" if all_acc is not None else "N/A",
        "brier":        all_brier,
    }

    return result
