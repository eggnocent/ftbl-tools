"""Read-only, chronological AH quarter-line EV calibration against exact quotes.

Usage: PYTHONPATH=. venv/bin/python -m backend.tools.calibrate_ah_exact_ev
The fit uses matches before the direction-policy change; later matches are a
holdout. Output files are diagnostics, never a production policy switch.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import random
import re
import sqlite3
from statistics import mean
from typing import Any

from backend.core.ah_settlement import HALF_LOSS, HALF_WIN, LOSS, PUSH, WIN, settle_ah
from backend.core.prediction.ah_ev_calibration import (
    CALIBRATION_VERSION, FIT_CUTOFF_DATE, quarter_ev_from_three_way,
)


_THREE_WAY = re.compile(r"Poisson:\s*H=([0-9.]+)%\s*D=([0-9.]+)%\s*A=([0-9.]+)%")
_QUERY = """
SELECT a.id, a.match_id, a.side, a.line, a.model_probability,
       a.entry_odds, a.entry_snapshot_at, a.profit_units, a.is_gated,
       a.actual_home_score, a.actual_away_score,
       p.created_at AS ah_created, p.feature_snapshot,
       x.created_at AS one_x_two_created, x.reasoning AS one_x_two_reasoning,
       m.match_date
FROM ah_forward_evaluations a
JOIN matches m ON m.id = a.match_id
LEFT JOIN predictions p ON p.id = a.prediction_id
LEFT JOIN predictions x ON x.match_id = a.match_id AND x.prediction_type = '1x2'
WHERE a.selector_arm = 'target_matched_exact_v2'
  AND a.entry_status = 'VALID' AND a.settlement_status = 'SETTLED'
  AND abs(a.line) = 0.25
"""


def _physical_quote_verified(db: sqlite3.Connection, row: dict[str, Any]) -> bool:
    snapshot = datetime.fromisoformat(row["entry_snapshot_at"])
    home_line = row["line"] if row["side"] == "Home" else -row["line"]
    quotes = db.execute(
        """SELECT handicap_line, home_odds, away_odds, fetched_at
           FROM match_odds WHERE match_id = ? AND market = 'spreads'
             AND lower(bookmaker) IN ('1xbet', '1xbet.com', '1xbet (eu)')""",
        (row["match_id"],),
    )
    for quote in quotes:
        if quote["handicap_line"] is None or abs(quote["handicap_line"] - home_line) > 1e-6:
            continue
        observed = datetime.fromisoformat(quote["fetched_at"])
        price = quote["home_odds"] if row["side"] == "Home" else quote["away_odds"]
        if (observed <= snapshot and snapshot - observed <= timedelta(minutes=5)
                and price is not None and abs(price - row["entry_odds"]) < 1e-6):
            return True
    return False


def collect_rows(db: sqlite3.Connection) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Use only same-decision, pre-kickoff forecasts and their frozen AH quote."""
    db.row_factory = sqlite3.Row
    exclusions: Counter[str] = Counter()
    rows: list[dict[str, Any]] = []
    for record in db.execute(_QUERY).fetchall():
        row = dict(record)
        if (not row["ah_created"] or not row["one_x_two_created"]
                or abs((datetime.fromisoformat(row["ah_created"])
                        - datetime.fromisoformat(row["one_x_two_created"])).total_seconds()) > 1):
            exclusions["not_same_decision"] += 1
            continue
        if row["entry_snapshot_at"] >= row["match_date"]:
            exclusions["not_pre_kickoff"] += 1
            continue
        match = _THREE_WAY.search(row["one_x_two_reasoning"] or "")
        if not match:
            exclusions["one_x_two_probabilities_missing"] += 1
            continue
        model = dict(zip(("home", "draw", "away"), (float(v) / 100 for v in match.groups())))
        try:
            odds_snapshot = json.loads(row["feature_snapshot"] or "{}").get("odds") or {}
        except (TypeError, json.JSONDecodeError):
            exclusions["market_snapshot_invalid"] += 1
            continue
        market = {key: odds_snapshot.get("implied_" + key) for key in ("home", "draw", "away")}
        try:
            market = {key: float(value) for key, value in market.items()}
        except (TypeError, ValueError):
            exclusions["market_probabilities_missing"] += 1
            continue
        if (min(market.values()) <= 0 or max(market.values()) >= 1
                or abs(sum(market.values()) - 1.0) > 0.002):
            exclusions["market_probabilities_invalid"] += 1
            continue
        market = {key: value / sum(market.values()) for key, value in market.items()}
        effective = (model["home"] if row["side"] == "Home" else model["away"])
        effective += (0.25 if row["line"] < 0 else 0.75) * model["draw"]
        if abs(effective - row["model_probability"]) > 0.01:
            exclusions["ah_one_x_two_model_mismatch"] += 1
            continue
        settlement = settle_ah(
            row["side"], row["line"], row["actual_home_score"], row["actual_away_score"]
        )
        if settlement is None:
            exclusions["settlement_invalid"] += 1
            continue
        payout = {
            WIN: row["entry_odds"] - 1, HALF_WIN: (row["entry_odds"] - 1) / 2,
            PUSH: 0.0, HALF_LOSS: -0.5, LOSS: -1.0,
        }[settlement.outcome]
        if abs(payout - row["profit_units"]) > 1e-6:
            exclusions["ledger_profit_mismatch"] += 1
            continue
        actual = 0 if row["actual_home_score"] > row["actual_away_score"] else (
            1 if row["actual_home_score"] == row["actual_away_score"] else 2
        )
        model_ev = quarter_ev_from_three_way(row["side"], row["line"], row["entry_odds"], model)
        market_ev = quarter_ev_from_three_way(row["side"], row["line"], row["entry_odds"], market)
        if model_ev is None or market_ev is None:
            exclusions["ev_invalid"] += 1
            continue
        row.update(
            model=model, market=market, actual=actual,
            model_ev=model_ev, market_ev=market_ev,
            physical_quote_verified=_physical_quote_verified(db, row),
            effective_cover_difference=abs(effective - row["model_probability"]),
        )
        rows.append(row)
    rows.sort(key=lambda item: (item["match_date"], item["id"]))
    return rows, dict(exclusions)


def metrics(rows: list[dict[str, Any]], model_weight: float) -> dict[str, Any]:
    if not rows:
        return {"n": 0}
    losses, briers, predictions = [], [], []
    for row in rows:
        probabilities = [
            model_weight * row["model"][key] + (1 - model_weight) * row["market"][key]
            for key in ("home", "draw", "away")
        ]
        losses.append(-math.log(max(probabilities[row["actual"]], 1e-12)))
        briers.append(sum((p - int(i == row["actual"])) ** 2 for i, p in enumerate(probabilities)))
        predictions.append(
            model_weight * row["model_ev"] + (1 - model_weight) * row["market_ev"]
        )
    positive = [row["profit_units"] for row, value in zip(rows, predictions) if value > 0]
    return {
        "n": len(rows), "log_loss": mean(losses), "brier": mean(briers),
        "mean_expected_profit": mean(predictions),
        "realized_roi": mean(row["profit_units"] for row in rows),
        "ev_minus_realized": mean(value - row["profit_units"] for row, value in zip(rows, predictions)),
        "positive_ev_count": len(positive),
        "positive_ev_realized_roi": mean(positive) if positive else None,
    }


def fit_weight(train: list[dict[str, Any]]) -> float:
    """Fit only on pre-policy outcomes, using a proper multiclass score."""
    if not train:
        raise ValueError("Calibration training sample is empty")
    return min((step / 100 for step in range(101)), key=lambda weight: metrics(train, weight)["log_loss"])


def _bootstrap_holdout_delta(rows: list[dict[str, Any]], rounds: int = 3000) -> list[float] | None:
    if len(rows) < 2:
        return None
    differences = [
        math.log(max(row["market"][("home", "draw", "away")[row["actual"]]], 1e-12))
        - math.log(max(row["model"][("home", "draw", "away")[row["actual"]]], 1e-12))
        for row in rows
    ]
    rng = random.Random(20260929)
    samples = sorted(mean(rng.choices(differences, k=len(differences))) for _ in range(rounds))
    return [samples[int(0.025 * rounds)], samples[int(0.975 * rounds)]]


def build_report(rows: list[dict[str, Any]], exclusions: dict[str, int]) -> dict[str, Any]:
    train = [row for row in rows if row["match_date"][:10] < FIT_CUTOFF_DATE]
    holdout = [row for row in rows if row["match_date"][:10] >= FIT_CUTOFF_DATE]
    weight = fit_weight(train)
    groups = {
        "train": train, "holdout": holdout,
        "holdout_odds_at_least_2": [row for row in holdout if row["entry_odds"] >= 2],
        "holdout_ungated": [row for row in holdout if not row["is_gated"]],
        "holdout_ungated_odds_at_least_2": [
            row for row in holdout if not row["is_gated"] and row["entry_odds"] >= 2
        ],
        "physical_quote_verified": [row for row in rows if row["physical_quote_verified"]],
    }
    return {
        "calibration_version": CALIBRATION_VERSION,
        "training_rule": f"match_date < {FIT_CUTOFF_DATE}",
        "holdout_rule": f"match_date >= {FIT_CUTOFF_DATE}",
        "fit_metric": "multiclass_log_loss",
        "fitted_model_weight": weight,
        "decision_use": "SHADOW_ONLY",
        "coverage": {
            "reconstructible": len(rows),
            "physical_quote_verified": sum(row["physical_quote_verified"] for row in rows),
            "mean_effective_cover_difference": mean(row["effective_cover_difference"] for row in rows),
            "exclusions": exclusions,
        },
        "groups": {
            name: {
                "market_anchor": metrics(group, 0.0),
                "fitted_blend": metrics(group, weight),
                "raw_model": metrics(group, 1.0),
            }
            for name, group in groups.items()
        },
        "holdout_model_minus_market_log_loss_bootstrap_95": _bootstrap_holdout_delta(holdout),
        "holdout_high_odds_model_minus_market_log_loss_bootstrap_95": _bootstrap_holdout_delta(
            groups["holdout_odds_at_least_2"]
        ),
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Asian Handicap exact-quote EV calibration", "",
        f"Calibration version: `{report['calibration_version']}`. Decision use: **shadow only**.", "",
        "The fitted model weight uses only matches before 9 September 2026; later matches",
        "are a chronological holdout. The market anchor is the frozen 1xBet no-vig",
        "1X2 probability vector. Every EV is calculated against the frozen exact AH odds",
        "with full/half win and loss payouts. Market-only weight 0 is a baseline,",
        "not proof that an independent positive betting edge exists.", "",
        f"Reconstructible contracts: **{report['coverage']['reconstructible']}**; physical exact quotes",
        f"verified: **{report['coverage']['physical_quote_verified']}**; fitted model weight:",
        f"**{report['fitted_model_weight']:.2f}**.", "",
        "| Cohort | N | Raw model log loss | Calibrated log loss | Raw model EV | Calibrated EV | Realized ROI |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name in ("train", "holdout", "holdout_odds_at_least_2", "holdout_ungated",
                 "holdout_ungated_odds_at_least_2", "physical_quote_verified"):
        group = report["groups"][name]
        raw, fitted = group["raw_model"], group["fitted_blend"]
        lines.append(
            f"| {name} | {raw['n']} | {raw.get('log_loss', 0):.3f} | "
            f"{fitted.get('log_loss', 0):.3f} | {raw.get('mean_expected_profit', 0):+.1%} | "
            f"{fitted.get('mean_expected_profit', 0):+.1%} | {raw.get('realized_roi', 0):+.1%} |"
        )
    lines.extend([
        "", "The holdout bootstrap interval for raw-model minus market-anchor log loss is",
        f"`{report['holdout_model_minus_market_log_loss_bootstrap_95']}`; for odds >=2.00 it is",
        f"`{report['holdout_high_odds_model_minus_market_log_loss_bootstrap_95']}`.", "",
        "**Interpretation:** The historical model adds no demonstrated predictive value",
        "over this single-bookmaker anchor in the fitted sample. The shadow calibration",
        "therefore puts zero weight on the model. Because that baseline almost never",
        "produces positive EV at the same bookmaker's execution price, this audit does",
        "not support an AH Best Bet cutover or a positive-EV claim. Collect forward",
        "exact-quote and closing evidence before promoting a new selection policy.", "",
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("football.db"))
    parser.add_argument(
        "--output-prefix", type=Path,
        default=Path("reports/diagnostics/ah_exact_ev_calibration_20260929"),
    )
    args = parser.parse_args(argv)
    with sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True) as db:
        rows, exclusions = collect_rows(db)
    report = build_report(rows, exclusions)
    args.output_prefix.parent.mkdir(parents=True, exist_ok=True)
    args.output_prefix.with_suffix(".json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    args.output_prefix.with_suffix(".md").write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps({"weight": report["fitted_model_weight"], "coverage": report["coverage"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
