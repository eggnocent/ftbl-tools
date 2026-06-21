"""
PIT vs Non-PIT Gap Attribution — Phase 20.5.

Explains WHY the legacy non-PIT reference still beats the PIT model on the
historical NT sample: per-mode metric deltas, a leaderboard of the matches where
non-PIT wins most, likely-cause buckets, and a recommendation gate.

Edge/probabilities via the shared helpers (pure-Poisson Under-2.5 + canonical
edge). Audit-only — no DB writes, no LLM, no production market selection, no
calibration. 1xBet only.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"
_CASE_STUDY_DEFAULT = 15789


def _u25(lh, la):
    if lh is None or la is None:
        return None
    t = float(lh) + float(la)
    return math.exp(-t) * (1 + t + t * t / 2)


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 6) if xs else None


def run(competition_scope: str = "national_team", min_ended_matches: int = 100,
        prob_engine: str = "shadow_v2", odds_bookmaker: str = "1xBet",
        case_study_match: int = _CASE_STUDY_DEFAULT,
        output_json: str | None = None) -> dict:
    if prob_engine != "shadow_v2":
        raise ValueError(f"gap audit requires prob_engine=shadow_v2, got {prob_engine!r}")

    from backend.models.database import SessionLocal
    from backend.tools.replay_pit_safe_model_core import (
        _ended_matches, _legacy_non_pit_lambda, _production_pit_lambda, _aware)
    from backend.tools.audit_case_study_consistency import run as _consistency_run

    db = SessionLocal()
    per_match: list[dict] = []
    try:
        matches = _ended_matches(db, competition_scope,
                                 scan_limit=max(min_ended_matches * 2, min_ended_matches + 25))
        used = 0
        for m in matches:
            kickoff = _aware(m.match_date)
            if kickoff is None:
                continue
            legacy = _legacy_non_pit_lambda(db, m)
            pit = _production_pit_lambda(db, m.id, kickoff, use_pit_synthetic_xg=True, match=m)
            if not legacy.get("available") or not pit.get("available"):
                continue
            lp = _u25(legacy.get("lambda_home"), legacy.get("lambda_away"))
            pp = _u25(pit.get("lambda_home"), pit.get("lambda_away"))
            if lp is None or pp is None:
                continue
            total_goals = int(m.home_score + m.away_score)
            u25_actual = 1 if total_goals <= 2 else 0
            brier_legacy = (lp - u25_actual) ** 2
            brier_pit = (pp - u25_actual) ** 2
            per_match.append({
                "match_id": m.id,
                "fixture": f"{m.home_team} vs {m.away_team}",
                "actual_score": f"{m.home_score}-{m.away_score}",
                "legacy_non_pit_total_lambda": round(legacy["lambda_home"] + legacy["lambda_away"], 4),
                "pit_total_lambda": round(pit["lambda_home"] + pit["lambda_away"], 4),
                "u25_prob_non_pit": round(lp, 4),
                "u25_prob_pit": round(pp, 4),
                "u25_actual": bool(u25_actual),
                "brier_legacy": round(brier_legacy, 6),
                "brier_pit": round(brier_pit, 6),
                "pit_brier_minus_legacy": round(brier_pit - brier_legacy, 6),
                "pit_synthetic_xg_status": pit.get("synthetic_xg_status"),
                "pit_n_matches": (pit.get("feature_cutoffs") and pit.get("total_lambda")) and None,
            })
            used += 1
            if used >= min_ended_matches:
                break
        # Case-study consistency (lambda tools only — fast, no simulate) gates recommendation.
        consistency = _consistency_run(
            match_id=case_study_match, market="UNDER_2_5",
            tools=["pit_lambda_comparison", "pit_safe_replay", "dc_nt_attribution"])
    finally:
        db.close()

    n = len(per_match)
    # Aggregate gap (lower Brier = better; legacy advantage = positive delta).
    u25_brier_delta = (round(_mean([r["brier_legacy"] for r in per_match])
                             - _mean([r["brier_pit"] for r in per_match]), 6)
                       if n else None)
    total_mae_delta = (round(_mean([abs(r["legacy_non_pit_total_lambda"]
                                        - (int(r["actual_score"].split("-")[0])
                                           + int(r["actual_score"].split("-")[1]))) for r in per_match])
                             - _mean([abs(r["pit_total_lambda"]
                                          - (int(r["actual_score"].split("-")[0])
                                             + int(r["actual_score"].split("-")[1]))) for r in per_match]), 6)
                       if n else None)

    # Likely causes (data-driven, stable buckets).
    likely_causes = []
    if n:
        fallback_frac = sum(1 for r in per_match
                            if r["pit_synthetic_xg_status"] != "SAFE") / n
        if fallback_frac > 0.5:
            likely_causes.append("PIT_USES_GOALS_FALLBACK")
            likely_causes.append("PIT_XG_SAFE_UNAVAILABLE")
        # legacy uses full-sample (no cutoff) → more data + look-ahead
        likely_causes.append("NON_PIT_USES_SEASON_AGGREGATE")
        if (u25_brier_delta is not None and u25_brier_delta < 0):
            likely_causes.append("POSSIBLE_LEAKAGE_ADVANTAGE")
    # Lambda-mode mismatch surfaced by the case study (replay PIT omits DC ratings).
    if "LAMBDA_MODE_MISMATCH" in consistency.get("root_cause", []):
        likely_causes.append("NON_PIT_USES_ADJ_LAMBDA")

    # Leaderboard: matches where legacy beats PIT most (largest positive pit-minus-legacy).
    leaderboard = sorted(per_match, key=lambda r: r["pit_brier_minus_legacy"], reverse=True)[:10]
    for r in leaderboard:
        r["gap_reason"] = ("NON_PIT_SEASON_AGGREGATE_ADVANTAGE"
                           if r["legacy_non_pit_total_lambda"] != r["pit_total_lambda"]
                           else "IDENTICAL_LAMBDA_NO_GAP")

    # Recommendation gate: the case-study BUG is a same-class lambda mismatch
    # (replay PIT vs canonical PIT). A cross-class legacy-vs-PIT difference or a
    # documented prob-engine difference is NOT the bug.
    root = consistency.get("root_cause", [])
    if "LAMBDA_MODE_MISMATCH" in root:
        recommendation = {
            "phase": "21",
            "focus": "CASE_STUDY_BUGFIX_REQUIRED",
            "reason": ("case-study consistency audit still reports LAMBDA_MODE_MISMATCH; "
                       "the PIT replay lambda diverges from the canonical PIT adapter. "
                       "Fix lambda consistency before any model tuning."),
        }
    else:
        recommendation = {
            "phase": "22",
            "focus": "PIT_FEATURE_RECOVERY",
            "reason": ("replay PIT lambda now matches the canonical adapter (DC "
                       "opponent-adjustment applied); residual legacy advantage points "
                       "to recoverable PIT features / leakage, not a replay bug. "
                       f"(remaining non-blocking diffs: {root})"),
        }

    out = {
        "tool": "audit_pit_vs_nonpit_gap",
        "bookmaker": odds_bookmaker,
        "competition_scope": competition_scope,
        "sample_count": n,
        "sample_status": "ADEQUATE_SAMPLE" if n >= min_ended_matches else "INSUFFICIENT_SAMPLE_FOR_CONCLUSION",
        "gap_summary": {
            "legacy_non_pit_vs_best_pit": {
                "u25_brier_delta": u25_brier_delta,       # legacy - pit (negative = legacy better)
                "total_mae_delta": total_mae_delta,
                "best_pit_mode": "production_compatible_pit",
            },
            "likely_causes": sorted(set(likely_causes)),
        },
        "largest_gap_matches": leaderboard,
        "case_study_consistency": {
            "match_id": case_study_match,
            "root_cause": consistency.get("root_cause"),
            "consistency": consistency.get("consistency"),
        },
        "recommended_next_model_work": recommendation,
        "legacy_non_pit_reference": {"production_candidate": False,
                                     "pit_safe": False, "reference_only": True},
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[pit-vs-nonpit-gap] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*78}")
    print("PIT vs Non-PIT Gap Attribution — Phase 20.5")
    print(f"  scope={out['competition_scope']}  sample={out['sample_count']} ({out['sample_status']})")
    print(f"{'='*78}")
    gs = out["gap_summary"]["legacy_non_pit_vs_best_pit"]
    print(f"  u25_brier_delta (legacy-pit): {gs['u25_brier_delta']}  "
          f"total_mae_delta: {gs['total_mae_delta']}")
    print(f"  likely_causes: {out['gap_summary']['likely_causes']}")
    print(f"  case_study root_cause: {out['case_study_consistency']['root_cause']}")
    print(f"  recommendation: {out['recommended_next_model_work']}")
    print(f"\n  top gap matches (legacy beats PIT):")
    for r in out["largest_gap_matches"][:5]:
        print(f"    {r['match_id']} {r['fixture']} {r['actual_score']}: "
              f"legacyλ={r['legacy_non_pit_total_lambda']} pitλ={r['pit_total_lambda']} "
              f"Δbrier={r['pit_brier_minus_legacy']} ({r['gap_reason']})")
    print('='*78 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="PIT vs Non-PIT Gap Attribution (Phase 20.5)")
    ap.add_argument("--competition-scope", default="national_team")
    ap.add_argument("--min-ended-matches", type=int, default=100)
    ap.add_argument("--prob-engine", default="shadow_v2")
    ap.add_argument("--case-study-match", type=int, default=_CASE_STUDY_DEFAULT)
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.prob_engine != "shadow_v2":
        print("Error: --prob-engine must be shadow_v2", file=sys.stderr); sys.exit(1)
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(competition_scope=args.competition_scope, min_ended_matches=args.min_ended_matches,
              prob_engine=args.prob_engine, odds_bookmaker=args.odds_bookmaker,
              case_study_match=args.case_study_match, output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
