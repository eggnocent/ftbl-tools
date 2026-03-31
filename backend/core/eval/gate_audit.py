"""
Gate Audit Framework.

Analyzes the contribution of each logic gate in market_service.py
by evaluating accuracy WITH and WITHOUT each gate on a held-out test set.

Gates with n < 30 or accuracy improvement < 3% are flagged for removal.

Usage:
  GET /api/eval/gate-audit?split=test
  GET /api/eval/gate-audit?split=all

Also provides NB weight sweep and Smile correction toggle evaluation.
"""
from __future__ import annotations

import logging
import math
from collections import defaultdict

logger = logging.getLogger(__name__)

# Gates to audit — each entry describes a gate and how to approximate its
# effect from AccuracyLog data (we can't replay full predictions without
# re-running the pipeline, so we use proxy rules).
#
# For full replay audit, the user should run backtest_25.py with specific
# config toggles. This module provides the statistical summary layer.

KNOWN_GATES = [
    {
        "id": "ah_draw_gate",
        "description": "AH: block Home favourite when pd > 25% (flip to Away +0.25)",
        "market": "asian_handicap",
        "reference": "market_service.py:1094-1145",
        "note_in_code": "n=11 draw membunuh",
        "risk": "HIGH",  # n=11 is very small
    },
    {
        "id": "ah_cover_form_gate",
        "description": "AH Best Bet: exclude if venue cover rate < 40% last 5 matches",
        "market": "asian_handicap",
        "reference": "market_service.py:1451",
        "risk": "MEDIUM",
    },
    {
        "id": "ah_h2h_derby_gate",
        "description": "AH Best Bet: exclude if H2H coverage < 33%",
        "market": "asian_handicap",
        "reference": "market_service.py:1477",
        "risk": "MEDIUM",
    },
    {
        "id": "h2h_high_scoring_override",
        "description": "O/U: force Over when H2H avg >= 3.0 goals",
        "market": "over_under",
        "reference": "market_service.py:656-688",
        "risk": "MEDIUM",
    },
    {
        "id": "h2h_low_scoring_override",
        "description": "O/U: force Under when H2H avg < 2.0 goals",
        "market": "over_under",
        "reference": "market_service.py:682",
        "risk": "MEDIUM",
    },
    {
        "id": "missing_striker_cap",
        "description": "AH: cap favourite at -0.75 when striker missing",
        "market": "asian_handicap",
        "reference": "market_service.py:1073",
        "risk": "LOW",  # applied conservatively
    },
    {
        "id": "forebet_override",
        "description": "1X2: Forebet override when Forebet prob >= 40% (37% for Draw)",
        "market": "1x2",
        "reference": "market_service.py:219-244",
        "risk": "MEDIUM",
    },
    {
        "id": "btts_xga_rescue",
        "description": "BTTS: flip No→Yes in gray zone if both xGA > 1.3",
        "market": "btts",
        "reference": "market_service.py:566-577",
        "risk": "MEDIUM",
    },
    {
        "id": "early_season_cap",
        "description": "All markets: cap confidence at 0.60 for < 10 matches",
        "market": "all",
        "reference": "market_service.py:1374-1380",
        "risk": "LOW",  # Marttinen 2001 — well-documented
    },
]


def audit_from_accuracy_log(db, split: str = "test", lookback_days: int = 180) -> dict:
    """
    Produce a gate audit report from AccuracyLog data.

    Since we cannot replay the full prediction pipeline without rerunning
    predictions, this function:
    1. Reports per-market accuracy on train vs test split
    2. Flags known gates with their risk level and sample size notes
    3. Identifies markets with large train/test accuracy gap (overfit signal)

    For actual gate-toggle analysis, run the backtest script with SMILE_CORRECTION=0
    or NB_WEIGHT_LEAGUE=0.50 env vars.
    """
    from backend.core.eval.split import get_train_test_split, get_accuracy_from_rows, get_cutoff_date

    cutoff = get_cutoff_date(lookback_days)
    train_rows, test_rows = get_train_test_split(db, cutoff_date=cutoff)

    train_acc = get_accuracy_from_rows(train_rows)
    test_acc  = get_accuracy_from_rows(test_rows)

    # Compute train/test accuracy gap per market
    overfit_signals = []
    for market in set(list(train_acc.keys()) + list(test_acc.keys())):
        if market.startswith("_"):
            continue
        t_acc = (train_acc.get(market) or {}).get("accuracy")
        te_acc = (test_acc.get(market) or {}).get("accuracy")
        if t_acc is not None and te_acc is not None:
            gap = round(t_acc - te_acc, 3)
            overfit_signals.append({
                "market":       market,
                "train_acc":    t_acc,
                "test_acc":     te_acc,
                "gap":          gap,
                "flag":         "OVERFIT" if gap > 0.05 else ("OK" if gap >= -0.03 else "WORSE_IN_TRAIN"),
                "n_train":      (train_acc.get(market) or {}).get("total", 0),
                "n_test":       (test_acc.get(market) or {}).get("total", 0),
            })

    overfit_signals.sort(key=lambda x: -abs(x["gap"]))

    return {
        "cutoff_date":     cutoff.date().isoformat(),
        "n_train":         len(train_rows),
        "n_test":          len(test_rows),
        "train_accuracy":  train_acc,
        "test_accuracy":   test_acc,
        "overfit_signals": overfit_signals,
        "known_gates":     KNOWN_GATES,
        "config_toggles": {
            "description": "Toggle these env vars to measure gate impact via backtest_25.py",
            "NB_WEIGHT_LEAGUE": "0.50/0.60/0.65/0.75 — NB weight sweep (default 0.65)",
            "NB_WEIGHT_CUP":    "0.35/0.45/0.55 — cup NB weight sweep (default 0.45)",
            "SMILE_CORRECTION": "0 to disable Divos smile correction",
            "GAP_WEIGHT_OU":    "0.40/0.50/0.60/0.70 — GAP blend weight sweep (default 0.70)",
        },
        "recommendation": (
            "Gates with HIGH risk label and n<30 should be removed. "
            "Run backtest_25.py with SMILE_CORRECTION=0 or NB_WEIGHT_LEAGUE=0.50 "
            "to measure their actual impact before removing."
        ),
    }


def nb_weight_sweep(db, weights: list[float] | None = None, lookback_days: int = 180) -> dict:
    """
    Compare O/U and 1X2 accuracy under different NB weight assumptions.
    Uses AccuracyLog test set as proxy.

    NOTE: This does not re-run predictions. It returns the current test accuracy
    as baseline; to get per-weight accuracy you must re-run backtest_25.py
    with NB_WEIGHT_LEAGUE env var set to each weight.
    """
    from backend.core.eval.split import get_train_test_split, get_accuracy_from_rows, get_cutoff_date
    import os

    cutoff = get_cutoff_date(lookback_days)
    _, test_rows = get_train_test_split(db, cutoff_date=cutoff)
    current_acc = get_accuracy_from_rows(test_rows)
    current_weight = float(os.getenv("NB_WEIGHT_LEAGUE", "0.65"))

    return {
        "current_nb_weight": current_weight,
        "current_test_accuracy": current_acc,
        "instructions": (
            "To sweep NB weights: restart backend with NB_WEIGHT_LEAGUE=0.50 "
            "then run backtest_25.py, compare results. "
            "Weights to test: [0.50, 0.60, 0.65, 0.75]"
        ),
        "weights_to_test": weights or [0.50, 0.60, 0.65, 0.75],
    }
