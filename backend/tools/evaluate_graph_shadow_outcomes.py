"""
Phase 4.5 — Shadow outcome evaluation hook.

Compares legacy λ vs graph shadow λ market probs against actual match results.
Computes Brier score, log-loss, hit/miss, and CLV vs 1xBet snapshot.

Rules:
  - NEVER writes to Prediction table or AccuracyLog
  - production_write=False always
  - used_for_final_prediction=False always
  - Bookmaker: 1xBet only
  - Engine: simple_poisson_v1

Usage:
    venv/bin/python -m backend.tools.evaluate_graph_shadow_outcomes \\
        --match-ids 15796,15789,15786,15787 \\
        --snapshot-json /tmp/shadow_prediction_snapshots.json \\
        --output-json /tmp/graph_shadow_outcomes.json
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_ENGINE = "simple_poisson_v1"
_BOOKMAKER = "1xBet"


# ── Math helpers ──────────────────────────────────────────────────────────────

def _brier_1x2(probs: dict, result_key: str) -> float | None:
    """
    Brier score for 1x2 market: mean(P_i - I_i)^2 over 3 outcomes.
    result_key: "home_win" | "draw" | "away_win"
    """
    outcomes = ["home_win", "draw", "away_win"]
    p_h = probs.get("home_win")
    p_d = probs.get("draw")
    p_a = probs.get("away_win")
    if any(v is None for v in [p_h, p_d, p_a]):
        return None
    actuals = {k: (1.0 if k == result_key else 0.0) for k in outcomes}
    model = {"home_win": p_h, "draw": p_d, "away_win": p_a}
    total = sum((model[k] - actuals[k]) ** 2 for k in outcomes) / 3
    return round(total, 6)


def _logloss_1x2(probs: dict, result_key: str) -> float | None:
    """Multiclass log-loss: -log(P[correct outcome])."""
    p = probs.get(result_key)
    if p is None:
        return None
    p_clipped = max(1e-7, min(1 - 1e-7, float(p)))
    return round(-math.log(p_clipped), 6)


def _hit_miss(probs: dict, result_key: str) -> dict:
    """Hit/miss for best-prob pick."""
    best = max(probs, key=lambda k: probs.get(k, 0), default=None)
    if best is None:
        return {"picked": None, "actual": result_key, "hit": None}
    return {
        "picked": best,
        "actual": result_key,
        "hit": (best == result_key),
        "picked_prob": probs.get(best),
    }


def _clv_pp(open_implied: float | None, close_implied: float | None) -> float | None:
    """CLV in percentage points: implied_close - implied_open (positive = value captured)."""
    if open_implied is None or close_implied is None:
        return None
    return round((open_implied - close_implied) * 100, 3)


def _result_key(home_score: int, away_score: int) -> str:
    if home_score > away_score:
        return "home_win"
    if away_score > home_score:
        return "away_win"
    return "draw"


# ── Module-level wrappers for testability ─────────────────────────────────────

def get_odds_summary(match_id: int, db):
    from backend.services.odds_service import get_odds_summary as _gos
    return _gos(match_id, db)


def build_lambda_trace(**kwargs) -> dict:
    from backend.core.prediction.lambda_trace import build_lambda_trace as _blt
    return _blt(**kwargs)


# ── Core evaluation ───────────────────────────────────────────────────────────

def evaluate_match(db, match_id: int, materialized: dict | None = None) -> dict:
    """Evaluate outcome for one match. Returns PENDING_RESULT if not finished."""
    from backend.models.database import Match
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets

    base = {
        "match_id": match_id,
        "engine": _ENGINE,
        "bookmaker": _BOOKMAKER,
        "used_for_final_prediction": False,
        "production_write": False,
        "not_used_for_market_selection": True,
    }

    match = db.query(Match).filter(Match.id == match_id).first()
    if match is None:
        return {**base, "status": "MATCH_NOT_FOUND"}

    base["fixture"] = f"{match.home_team} vs {match.away_team}"
    base["league"]  = match.league
    base["status_db"] = match.status

    # Check if finished
    is_finished = (
        match.status in ("finished", "complete", "final") and
        match.home_score is not None and match.away_score is not None
    )

    if not is_finished:
        return {**base, "status": "PENDING_RESULT", "legacy_probs": None,
                "shadow_probs": None, "result": None, "metrics": None}

    result_key = _result_key(int(match.home_score), int(match.away_score))
    actual_result = {
        "home_score": int(match.home_score),
        "away_score": int(match.away_score),
        "result_key": result_key,
    }

    try:
        # λ from materialized snapshot or placeholder
        lam_h, lam_a = 1.3, 1.3
        lam_source = "placeholder_1_3"
        lam_warnings: list[str] = []
        if materialized:
            ll = materialized.get("legacy_lambda", {})
            if ll.get("home") is not None and ll.get("away") is not None:
                lam_h = float(ll["home"])
                lam_a = float(ll["away"])
                lam_source = materialized.get("legacy_lambda_source", "materialized_snapshot")
        if lam_source == "placeholder_1_3":
            lam_warnings.append("LAMBDA_PLACEHOLDER_1_3")

        # Shadow λ from lambda trace
        try:
            from backend.core.prediction.feature_builder import (
                build_prediction_features as _bpf,
            )
            gf = _bpf(db, match_id, mode="snapshot")
        except Exception:
            gf = {}
        trace = build_lambda_trace(
            match_id=match_id,
            legacy_lambda_home=lam_h,
            legacy_lambda_away=lam_a,
            graph_features=gf,
            mode="shadow",
            include_shadow_probabilities=False,
        )
        shadow_h = trace["graph_shadow"]["lambda_home"]
        shadow_a = trace["graph_shadow"]["lambda_away"]

        # Market probs (simple Poisson only, NOT production ensemble)
        legacy_mkts  = compute_full_shadow_markets(lam_h, lam_a)
        shadow_mkts  = compute_full_shadow_markets(shadow_h, shadow_a)

        leg_probs = legacy_mkts.get("1x2", {})
        sha_probs = shadow_mkts.get("1x2", {})

        # Brier + log-loss
        leg_brier   = _brier_1x2(leg_probs, result_key)
        sha_brier   = _brier_1x2(sha_probs, result_key)
        leg_logloss = _logloss_1x2(leg_probs, result_key)
        sha_logloss = _logloss_1x2(sha_probs, result_key)
        leg_hit     = _hit_miss(leg_probs, result_key)
        sha_hit     = _hit_miss(sha_probs, result_key)

        # CLV vs 1xBet snapshot
        odds = get_odds_summary(match_id, db)
        clv_h = _clv_pp(
            (odds or {}).get("h2h", {}).get("implied_home"),
            (odds or {}).get("h2h_close", {}).get("implied_home"),
        ) if odds else None

        metrics = {
            "legacy_brier_1x2":   leg_brier,
            "shadow_brier_1x2":   sha_brier,
            "brier_delta":        (round(sha_brier - leg_brier, 6)
                                   if leg_brier is not None and sha_brier is not None
                                   else None),
            "legacy_logloss_1x2": leg_logloss,
            "shadow_logloss_1x2": sha_logloss,
            "logloss_delta":      (round(sha_logloss - leg_logloss, 6)
                                   if leg_logloss is not None and sha_logloss is not None
                                   else None),
            "legacy_hit":         leg_hit,
            "shadow_hit":         sha_hit,
            "clv_vs_1xbet_pp":    clv_h,
            "clv_note": ("CLV not available: no closing odds" if clv_h is None else
                         "CLV from 1xBet open vs close implied"),
        }

        return {
            **base,
            "status": "EVALUATED",
            "lambda_source": lam_source,
            "lambda_warnings": lam_warnings,
            "legacy": {"lambda": {"home": lam_h, "away": lam_a}},
            "graph_shadow": {"lambda": {"home": shadow_h, "away": shadow_a}},
            "legacy_probs": leg_probs,
            "shadow_probs": sha_probs,
            "result": actual_result,
            "metrics": metrics,
        }

    except Exception as e:
        logger.error(f"evaluate_match {match_id} failed: {e}", exc_info=True)
        return {**base, "status": "ERROR", "error": str(e)}


def run(match_ids: list[int],
        snapshot_json: str | None = None,
        output_json: str | None = None) -> dict:
    from backend.models.database import SessionLocal

    materialized_index: dict[int, dict] = {}
    if snapshot_json:
        with open(snapshot_json) as f:
            data = json.load(f)
        for r in data.get("results", []):
            mid = r.get("match_id")
            if mid is not None:
                materialized_index[int(mid)] = r

    db = SessionLocal()
    results = []
    try:
        for mid in match_ids:
            r = evaluate_match(db, mid, materialized=materialized_index.get(int(mid)))
            results.append(r)
            status = r.get("status", "?")
            fixture = r.get("fixture", str(mid))
            if status == "EVALUATED":
                m = r.get("metrics", {})
                lb = m.get("legacy_brier_1x2", "?")
                sb = m.get("shadow_brier_1x2", "?")
                logger.info(f"  ✓ {fixture}: brier legacy={lb} shadow={sb}")
            else:
                logger.info(f"  [{status}] {fixture}")
    finally:
        db.close()

    pending = sum(1 for r in results if r.get("status") == "PENDING_RESULT")
    evaluated = sum(1 for r in results if r.get("status") == "EVALUATED")
    errors = sum(1 for r in results if r.get("status") == "ERROR")

    # Aggregate metrics over evaluated matches
    def _avg(key: str) -> float | None:
        vals = [r["metrics"][key] for r in results
                if r.get("status") == "EVALUATED" and
                r.get("metrics", {}).get(key) is not None]
        return round(sum(vals) / len(vals), 6) if vals else None

    summary = {
        "match_count": len(match_ids),
        "pending_count": pending,
        "evaluated_count": evaluated,
        "error_count": errors,
        "avg_legacy_brier_1x2": _avg("legacy_brier_1x2"),
        "avg_shadow_brier_1x2": _avg("shadow_brier_1x2"),
        "avg_legacy_logloss_1x2": _avg("legacy_logloss_1x2"),
        "avg_shadow_logloss_1x2": _avg("shadow_logloss_1x2"),
        "shadow_hits": sum(
            1 for r in results if r.get("status") == "EVALUATED" and
            (r.get("metrics", {}).get("shadow_hit") or {}).get("hit") is True
        ),
        "legacy_hits": sum(
            1 for r in results if r.get("status") == "EVALUATED" and
            (r.get("metrics", {}).get("legacy_hit") or {}).get("hit") is True
        ),
    }

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "engine": _ENGINE,
        "bookmaker": _BOOKMAKER,
        "used_for_final_prediction": False,
        "production_write": False,
        "summary": summary,
        "results": results,
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[EvaluateShadowOutcomes] Report written to {output_json}")

    return report


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(
        description="Graph shadow outcome evaluation (Phase 4.5)")
    ap.add_argument("--match-ids", required=True)
    ap.add_argument("--snapshot-json", default=None)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    ids = [int(x.strip()) for x in args.match_ids.split(",")]
    report = run(ids, snapshot_json=args.snapshot_json, output_json=args.output_json)

    if not args.quiet:
        s = report["summary"]
        print(f"\n{'='*60}")
        print(f"Shadow Outcome Evaluation — {report['generated_at'][:10]}")
        print(f"Engine: {report['engine']} | Bookmaker: {report['bookmaker']}")
        print(f"used_for_final_prediction=False | production_write=False")
        print(f"{'='*60}")
        print(f"  Matches:   {s['match_count']}  "
              f"Pending: {s['pending_count']}  Evaluated: {s['evaluated_count']}")
        if s["evaluated_count"] > 0:
            print(f"  Avg Brier:   legacy={s.get('avg_legacy_brier_1x2')}  "
                  f"shadow={s.get('avg_shadow_brier_1x2')}")
            print(f"  Avg LogLoss: legacy={s.get('avg_legacy_logloss_1x2')}  "
                  f"shadow={s.get('avg_shadow_logloss_1x2')}")
            print(f"  Hits:        legacy={s['legacy_hits']}  shadow={s['shadow_hits']} "
                  f"(out of {s['evaluated_count']})")
        print()


if __name__ == "__main__":
    main()
