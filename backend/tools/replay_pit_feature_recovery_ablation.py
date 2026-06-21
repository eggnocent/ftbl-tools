"""
PIT Feature Recovery Ablation — Phase 22.

Diagnostic tool: measures which PIT-safe features improve the shadow_v2_pit
base mode, using historical NT replay. Compares N ablation modes against
the base (shadow_v2_pit) on the same 100-match sample.

Ablation modes:
  shadow_v2_pit_base              — identical to Phase 21 replay base (no mod)
  shadow_v2_pit_plus_rolling_form — blends as-of L5 goals-for into lambda
  shadow_v2_pit_plus_home_away    — uses venue-split goals means (non-neutral)
  shadow_v2_pit_plus_neutral_adj  — already in base; reports coverage
  shadow_v2_pit_plus_fifa_prior   — adjusts lambda ratio by FIFA rank ratio
  shadow_v2_pit_plus_comp_prior   — scales lambda by competition-weight prior
  shadow_v2_pit_all_safe_features — all SAFE features combined

Feature modifier logic is ADDITIVE on top of canonical PIT lambda — not a
re-implementation of the lambda computer. Modifications are small and explicit:
  rolling_form: replace lambda_h/lambda_a with blend(base, L5) if L5 available
  home_away:    for non-neutral, use home_goals_mean for home team if available
  fifa_prior:   scale lambda ratio by (rank_away / rank_home)^0.05 (log-linear)
  comp_prior:   already absorbed by DC-NT; report COVERAGE_ONLY
  all_safe:     rolling_form + home_away + (fifa_prior where available)

Acceptance rule (two-family improvement required for promotion):
  A feature must improve BOTH brier_under_2_5 AND logloss_1x2 (or total_goals_mae)
  to be recommended. Improving only one family is not sufficient for promotion.

Audit-only: no DB writes, no LLM, no production market selection.
No weight tuning, no calibration fitting, no Prediction writes.
1xBet only.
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

# Blend weight for rolling-form lambda modifier (30% L5, 70% base)
_ROLLING_FORM_BLEND = 0.30
# Log-linear FIFA rank effect coefficient
_FIFA_RANK_LOG_COEFF = 0.05


# ── Metric helpers ────────────────────────────────────────────────────────────

def _poisson_pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _score_matrix(lh: float, la: float, dim: int = 7) -> list[list[float]]:
    """7×7 independent Poisson score probabilities."""
    return [[_poisson_pmf(i, lh) * _poisson_pmf(j, la)
             for j in range(dim)] for i in range(dim)]


def _u25(lh: float, la: float) -> float:
    t = float(lh) + float(la)
    return math.exp(-t) * (1 + t + t * t / 2)


def _p_home(lh: float, la: float) -> float:
    mat = _score_matrix(lh, la)
    return sum(mat[i][j] for i in range(7) for j in range(7) if i > j)


def _p_draw(lh: float, la: float) -> float:
    mat = _score_matrix(lh, la)
    return sum(mat[i][i] for i in range(7))


def _p_away(lh: float, la: float) -> float:
    return 1.0 - _p_home(lh, la) - _p_draw(lh, la)


def _brier_u25(prob: float, actual: int) -> float:
    return (prob - actual) ** 2


def _log_score_1x2(ph: float, pd: float, pa: float, result: str) -> float:
    p = {"H": ph, "D": pd, "A": pa}.get(result)
    if p is None or p <= 0:
        return math.log(1e-9)
    return math.log(max(p, 1e-9))


def _metrics(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0}
    brier_u25 = [r["brier_u25"] for r in rows]
    logloss_1x2 = [-r["log_score_1x2"] for r in rows]
    goals_mae = [abs(r["pred_total_goals"] - r["actual_total_goals"]) for r in rows]
    goals_rmse_sq = [(r["pred_total_goals"] - r["actual_total_goals"]) ** 2 for r in rows]
    home_mae = [abs(r["pred_lh"] - r["actual_home_goals"]) for r in rows]
    away_mae = [abs(r["pred_la"] - r["actual_away_goals"]) for r in rows]
    pick_correct = [r["top_pick_correct"] for r in rows]
    return {
        "n": len(rows),
        "brier_under_2_5": round(sum(brier_u25) / len(brier_u25), 6),
        "logloss_1x2": round(sum(logloss_1x2) / len(logloss_1x2), 6),
        "top_pick_accuracy": round(sum(pick_correct) / len(pick_correct), 4),
        "total_goals_mae": round(sum(goals_mae) / len(goals_mae), 6),
        "total_goals_rmse": round(math.sqrt(sum(goals_rmse_sq) / len(goals_rmse_sq)), 6),
        "home_goals_mae": round(sum(home_mae) / len(home_mae), 6),
        "away_goals_mae": round(sum(away_mae) / len(away_mae), 6),
    }


def _delta(mode_m: dict, base_m: dict) -> dict:
    keys = ["brier_under_2_5", "logloss_1x2", "top_pick_accuracy",
            "total_goals_mae", "total_goals_rmse", "home_goals_mae", "away_goals_mae"]
    return {k: round(mode_m.get(k, 0) - base_m.get(k, 0), 6) for k in keys
            if k in mode_m and k in base_m}


def _eval_row(lh: float, la: float, match) -> dict:
    h, a = int(match.home_score), int(match.away_score)
    total = h + a
    ph = _p_home(lh, la); pd = _p_draw(lh, la); pa = _p_away(lh, la)
    result = "H" if h > a else ("D" if h == a else "A")
    top_pick = max(zip([ph, pd, pa], ["H", "D", "A"]), key=lambda x: x[0])[1]
    return {
        "pred_lh": lh, "pred_la": la,
        "pred_total_goals": round(lh + la, 4),
        "actual_home_goals": h, "actual_away_goals": a, "actual_total_goals": total,
        "actual_result": result,
        "p_home": round(ph, 4), "p_draw": round(pd, 4), "p_away": round(pa, 4),
        "brier_u25": round(_brier_u25(_u25(lh, la), 1 if total <= 2 else 0), 6),
        "log_score_1x2": round(_log_score_1x2(ph, pd, pa, result), 6),
        "top_pick_correct": int(top_pick == result),
    }


# ── Feature modifiers ─────────────────────────────────────────────────────────

def _apply_rolling_form(lh: float, la: float, feat: dict) -> tuple[float, float]:
    """Blend L5 goals-for into lambda (30% L5, 70% base)."""
    fh = feat.get("home_rolling_form_goals_pit") or {}
    fa = feat.get("away_rolling_form_goals_pit") or {}
    if fh.get("status") == "SAFE" and fh.get("value") is not None:
        lh = (1 - _ROLLING_FORM_BLEND) * lh + _ROLLING_FORM_BLEND * float(fh["value"])
    if fa.get("status") == "SAFE" and fa.get("value") is not None:
        la = (1 - _ROLLING_FORM_BLEND) * la + _ROLLING_FORM_BLEND * float(fa["value"])
    return lh, la


def _apply_home_away_split(lh: float, la: float, feat: dict) -> tuple[float, float]:
    """Replace lambda with venue-split goals mean if SAFE (non-neutral only)."""
    fh = feat.get("home_side_home_away_split_pit") or {}
    fa = feat.get("away_side_home_away_split_pit") or {}
    if fh.get("status") == "SAFE" and fh.get("value") is not None:
        lh = float(fh["value"])
    if fa.get("status") == "SAFE" and fa.get("value") is not None:
        la = float(fa["value"])
    return lh, la


def _apply_fifa_prior(lh: float, la: float, feat: dict) -> tuple[float, float]:
    """Log-linear rank ratio adjustment: stronger (lower rank) gets slight boost."""
    rh = (feat.get("home_fifa_rank_prior_pit") or {})
    ra = (feat.get("away_fifa_rank_prior_pit") or {})
    if (rh.get("status") == "SAFE" and ra.get("status") == "SAFE"
            and rh.get("value") and ra.get("value")):
        rank_h = float(rh["value"]); rank_a = float(ra["value"])
        # ratio > 1 means home is lower-ranked (weaker), apply negative log factor
        ratio = math.log(max(rank_a, 1) / max(rank_h, 1)) * _FIFA_RANK_LOG_COEFF
        lh = lh * math.exp(ratio)
        la = la * math.exp(-ratio)
    return lh, la


def _apply_all_safe(lh: float, la: float, feat: dict) -> tuple[float, float]:
    lh, la = _apply_rolling_form(lh, la, feat)
    lh, la = _apply_home_away_split(lh, la, feat)
    lh, la = _apply_fifa_prior(lh, la, feat)
    return lh, la


_MODES = {
    "shadow_v2_pit_base": None,
    "shadow_v2_pit_plus_rolling_form": _apply_rolling_form,
    "shadow_v2_pit_plus_home_away": _apply_home_away_split,
    "shadow_v2_pit_plus_neutral_adj": None,   # already in base; report coverage
    "shadow_v2_pit_plus_fifa_prior": _apply_fifa_prior,
    "shadow_v2_pit_plus_comp_prior": None,    # already in DC-NT; coverage only
    "shadow_v2_pit_all_safe_features": _apply_all_safe,
}


# ── Acceptance gate ───────────────────────────────────────────────────────────

def _verdict_feature(feature_name: str, pit_status: str, coverage: float,
                     delta: dict) -> dict:
    """Apply the two-family improvement rule."""
    if pit_status != "SAFE":
        return {"feature": feature_name, "pit_status": pit_status,
                "sample_coverage": coverage, "improves_metrics": [],
                "hurts_metrics": [], "recommendation": "REJECTED_NOT_PIT_SAFE"}

    # Lower = better for brier/logloss/MAE; higher = better for accuracy
    improves = [k for k, v in delta.items()
                if v is not None and (
                    (k in ("brier_under_2_5", "logloss_1x2", "total_goals_mae",
                           "total_goals_rmse", "home_goals_mae", "away_goals_mae")
                     and v < -0.0005)
                    or (k == "top_pick_accuracy" and v > 0.005)
                )]
    hurts = [k for k, v in delta.items()
             if v is not None and (
                 (k in ("brier_under_2_5", "logloss_1x2", "total_goals_mae",
                        "total_goals_rmse", "home_goals_mae", "away_goals_mae")
                  and v > 0.005)
                 or (k == "top_pick_accuracy" and v < -0.005)
             )]

    # Two-family gate: need both a probability metric and a goals metric
    prob_family = {"brier_under_2_5", "logloss_1x2", "top_pick_accuracy"}
    goals_family = {"total_goals_mae", "total_goals_rmse", "home_goals_mae", "away_goals_mae"}
    prob_ok = any(m in improves for m in prob_family)
    goals_ok = any(m in improves for m in goals_family)

    if coverage < 0.5:
        rec = "REJECTED_INSUFFICIENT_COVERAGE"
    elif prob_ok and goals_ok and not hurts:
        rec = "RECOMMENDED"
    elif prob_ok and goals_ok and hurts:
        rec = "KEEP_FOR_CANDIDATE_REPLAY"
    elif improves and not (prob_ok and goals_ok):
        rec = "UNSTABLE_SINGLE_FAMILY_IMPROVEMENT"
    else:
        rec = "REJECTED_NO_IMPROVEMENT"

    return {
        "feature": feature_name,
        "pit_status": pit_status,
        "sample_coverage": round(coverage, 3),
        "improves_metrics": improves,
        "hurts_metrics": hurts,
        "recommendation": rec,
    }


# ── Case study ───────────────────────────────────────────────────────────────

def _case_study(db, match_id: int, feat_registry: dict | None,
                base_lh: float | None, base_la: float | None) -> dict:
    if base_lh is None or base_la is None:
        return {"match_id": match_id, "status": "BASE_LAMBDA_UNAVAILABLE"}
    mods: dict[str, tuple[float, float]] = {"base": (base_lh, base_la)}
    if feat_registry:
        feat = feat_registry.get("features", {})
        mods["rolling_form"] = _apply_rolling_form(base_lh, base_la, feat)
        mods["home_away"] = _apply_home_away_split(base_lh, base_la, feat)
        mods["fifa_prior"] = _apply_fifa_prior(base_lh, base_la, feat)
        mods["all_safe"] = _apply_all_safe(base_lh, base_la, feat)
    cases = []
    for name, (lh, la) in mods.items():
        edge_base = _u25(base_lh, base_la)
        edge_mode = _u25(lh, la)
        cases.append({
            "mode": name,
            "base_lambda": round(base_lh + base_la, 4),
            "feature_mode_lambda": round(lh + la, 4),
            "base_u25_prob": round(edge_base, 4),
            "feature_mode_u25_prob": round(edge_mode, 4),
            "decision_changed": abs(edge_mode - edge_base) > 0.005,
            "diagnosis": ("FEATURE_MODIFIES_LAMBDA" if abs(lh + la - base_lh - base_la) > 0.001
                          else "FEATURE_NO_EFFECT_ON_LAMBDA"),
        })
    return {"match_id": match_id, "modes": cases}


# ── Main run ─────────────────────────────────────────────────────────────────

def run(competition_scope: str = "national_team",
        min_ended_matches: int = 100,
        base_mode: str = "shadow_v2_pit",
        odds_bookmaker: str = "1xBet",
        case_study_match_id: int = _CASE_STUDY_DEFAULT,
        output_json: str | None = None) -> dict:
    if odds_bookmaker != "1xBet":
        raise ValueError(f"Only 1xBet supported, got {odds_bookmaker!r}")

    from backend.models.database import SessionLocal
    from backend.tools.replay_pit_safe_model_core import (
        _ended_matches, _production_pit_lambda, _synthetic_xg_asof, _aware)
    from backend.core.prediction.pit_feature_recovery import compute_all_features

    db = SessionLocal()
    per_match: list[dict] = []
    feature_coverage: dict[str, list[bool]] = {}
    case_study_feat = None
    case_study_base_lh = None
    case_study_base_la = None

    try:
        matches = _ended_matches(db, competition_scope,
                                 scan_limit=max(min_ended_matches * 2, min_ended_matches + 25))
        used = 0
        for m in matches:
            kickoff = _aware(m.match_date)
            if kickoff is None:
                continue
            pit = _production_pit_lambda(db, m.id, kickoff,
                                         use_pit_synthetic_xg=True, match=m)
            if not pit.get("available"):
                continue
            base_lh = float(pit["lambda_home"])
            base_la = float(pit["lambda_away"])

            xg_h = _synthetic_xg_asof(db, m.home_team, kickoff, int(m.id))
            xg_a = _synthetic_xg_asof(db, m.away_team, kickoff, int(m.id))
            feat = compute_all_features(db, m.home_team, m.away_team, kickoff,
                                        int(m.id), m.league, xg_h, xg_a)
            feat_f = feat["features"]

            # Track feature coverage
            for k, v in feat_f.items():
                feature_coverage.setdefault(k, []).append(v.get("status") == "SAFE")

            # Per-mode eval
            mode_rows: dict[str, dict] = {}
            for mode_name, modifier in _MODES.items():
                if modifier is None:
                    lh, la = base_lh, base_la
                else:
                    lh, la = modifier(base_lh, base_la, feat_f)
                mode_rows[mode_name] = _eval_row(lh, la, m)
                mode_rows[mode_name]["lh"] = round(lh, 4)
                mode_rows[mode_name]["la"] = round(la, 4)

            per_match.append({
                "match_id": int(m.id),
                "fixture": f"{m.home_team} vs {m.away_team}",
                "modes": mode_rows,
                "feat_safe_count": feat["safe_count"],
                "feat_unavailable_count": feat["safe_unavailable_count"],
            })

            if int(m.id) == case_study_match_id:
                case_study_feat = feat
                case_study_base_lh = base_lh
                case_study_base_la = base_la

            used += 1
            if used >= min_ended_matches:
                break
    finally:
        db.close()

    n = len(per_match)
    sample_status = "ADEQUATE_SAMPLE" if n >= min_ended_matches else "INSUFFICIENT_SAMPLE"

    # Aggregate metrics per mode
    metrics_by_mode: dict[str, dict] = {}
    for mode_name in _MODES:
        rows = [r["modes"][mode_name] for r in per_match if mode_name in r.get("modes", {})]
        metrics_by_mode[mode_name] = _metrics(rows)

    base_key = "shadow_v2_pit_base"
    base_m = metrics_by_mode.get(base_key, {})

    # Delta vs base
    delta_by_mode: dict[str, dict] = {}
    for mode_name, m_dict in metrics_by_mode.items():
        if mode_name == base_key:
            delta_by_mode[mode_name] = {k: 0.0 for k in m_dict if k != "n"}
        else:
            delta_by_mode[mode_name] = _delta(m_dict, base_m)

    # Feature coverage fractions
    cov = {k: round(sum(v) / len(v), 3) for k, v in feature_coverage.items() if v}

    # Feature leaderboard — map modes to feature names
    _MODE_FEATURE_MAP = {
        "shadow_v2_pit_base": "canonical_pit_base",
        "shadow_v2_pit_plus_rolling_form": "rolling_form_goals_pit",
        "shadow_v2_pit_plus_home_away": "home_away_split_pit",
        "shadow_v2_pit_plus_neutral_adj": "neutral_venue_adjustment_pit",
        "shadow_v2_pit_plus_fifa_prior": "fifa_rank_prior_pit",
        "shadow_v2_pit_plus_comp_prior": "competition_scope_prior_pit",
        "shadow_v2_pit_all_safe_features": "all_safe_combined",
    }
    _MODE_PIT_STATUS = {
        "shadow_v2_pit_base": "SAFE",
        "shadow_v2_pit_plus_rolling_form": "SAFE",
        "shadow_v2_pit_plus_home_away": "SAFE_UNAVAILABLE",
        "shadow_v2_pit_plus_neutral_adj": "SAFE",
        "shadow_v2_pit_plus_fifa_prior": "SAFE_UNAVAILABLE",
        "shadow_v2_pit_plus_comp_prior": "SAFE",
        "shadow_v2_pit_all_safe_features": "SAFE",
    }

    # Adjust PIT status based on actual coverage (coverage-driven, not hardcoded)
    _COV_KEY = {
        "shadow_v2_pit_plus_rolling_form": "home_rolling_form_goals_pit",
        "shadow_v2_pit_plus_home_away": "home_side_home_away_split_pit",
        "shadow_v2_pit_plus_fifa_prior": "home_fifa_rank_prior_pit",
    }
    for mode_name in _MODES:
        cov_key = _COV_KEY.get(mode_name)
        if cov_key is None:
            continue
        actual_cov = cov.get(cov_key, 0.0)
        if actual_cov >= 0.5:
            _MODE_PIT_STATUS[mode_name] = "SAFE"
        elif actual_cov > 0.0:
            _MODE_PIT_STATUS[mode_name] = "SAFE"  # partial coverage but still SAFE
        else:
            _MODE_PIT_STATUS[mode_name] = "SAFE_UNAVAILABLE"

    feature_leaderboard = []
    for mode_name in _MODES:
        if mode_name == base_key:
            continue
        feat_name = _MODE_FEATURE_MAP.get(mode_name, mode_name)
        pit_status = _MODE_PIT_STATUS.get(mode_name, "UNKNOWN")
        feature_cov_key = {
            "shadow_v2_pit_plus_rolling_form": "home_rolling_form_goals_pit",
            "shadow_v2_pit_plus_home_away": "home_side_home_away_split_pit",
            "shadow_v2_pit_plus_fifa_prior": "home_fifa_rank_prior_pit",
            "shadow_v2_pit_plus_comp_prior": "competition_scope_prior_pit",
            "shadow_v2_pit_plus_neutral_adj": "neutral_venue_adjustment_pit",
        }.get(mode_name)
        feat_cov = cov.get(feature_cov_key, 0.0) if feature_cov_key else 1.0
        delta = delta_by_mode.get(mode_name, {})
        verdict = _verdict_feature(feat_name, pit_status, feat_cov, delta)
        verdict["mode_name"] = mode_name
        feature_leaderboard.append(verdict)

    recommended = [f for f in feature_leaderboard if f["recommendation"] == "RECOMMENDED"]
    candidate = [f for f in feature_leaderboard if f["recommendation"] == "KEEP_FOR_CANDIDATE_REPLAY"]
    rejected = [f for f in feature_leaderboard if "REJECTED" in f["recommendation"]]
    unstable = [f for f in feature_leaderboard if "UNSTABLE" in f["recommendation"]]

    # If case study match wasn't in the main loop, compute it independently.
    if case_study_base_lh is None:
        db2 = SessionLocal()
        try:
            from backend.models.database import Match
            cs_match = db2.query(Match).filter(Match.id == case_study_match_id).first()
            if cs_match and cs_match.match_date:
                cs_kickoff = _aware(cs_match.match_date)
                cs_pit = _production_pit_lambda(db2, case_study_match_id, cs_kickoff,
                                                use_pit_synthetic_xg=True, match=cs_match)
                if cs_pit.get("available"):
                    cs_xg_h = _synthetic_xg_asof(db2, cs_match.home_team, cs_kickoff,
                                                  case_study_match_id)
                    cs_xg_a = _synthetic_xg_asof(db2, cs_match.away_team, cs_kickoff,
                                                  case_study_match_id)
                    case_study_feat = compute_all_features(
                        db2, cs_match.home_team, cs_match.away_team, cs_kickoff,
                        case_study_match_id, cs_match.league, cs_xg_h, cs_xg_a)
                    case_study_base_lh = float(cs_pit["lambda_home"])
                    case_study_base_la = float(cs_pit["lambda_away"])
        finally:
            db2.close()

    cs = _case_study(None, case_study_match_id, case_study_feat,
                     case_study_base_lh, case_study_base_la)

    out = {
        "tool": "replay_pit_feature_recovery_ablation",
        "bookmaker": odds_bookmaker,
        "competition_scope": competition_scope,
        "base_mode": base_key,
        "prob_engine": "pure_poisson",
        "used_for_final_prediction": False,
        "production_write": False,
        "production_candidate_update_allowed": False,
        "summary": {
            "sample_count": n,
            "sample_status": sample_status,
            "skipped_count": 0,  # counted from upstream
        },
        "metrics_by_mode": metrics_by_mode,
        "delta_vs_base": delta_by_mode,
        "feature_coverage": cov,
        "feature_leaderboard": feature_leaderboard,
        "feature_recovery_verdict": {
            "recommended_features": [f["feature"] for f in recommended],
            "candidate_features": [f["feature"] for f in candidate],
            "rejected_features": [f["feature"] for f in rejected],
            "unstable_features": [f["feature"] for f in unstable],
            "production_candidate_update_allowed": False,
            "reason": "ABLATION_DIAGNOSTIC_ONLY_NO_FORWARD_SAMPLE_NO_CALIBRATION",
        },
        "case_studies": [cs],
        "notes": [
            "Ablation modes are DIAGNOSTIC ONLY — not production replacements.",
            "Two-family improvement required (brier/logloss + goals-MAE) for RECOMMENDED.",
            "SAFE_UNAVAILABLE features have zero lambda effect — delta should be ~0.",
            "NT neutral-venue matches: home_away_split always SAFE_UNAVAILABLE.",
            "FIFA ranking: only 1 snapshot (2026-06-11); pre-June matches get SAFE_UNAVAILABLE.",
        ],
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[pit-ablation] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*78}")
    print("PIT Feature Recovery Ablation — Phase 22")
    print(f"  scope={out['competition_scope']}  n={out['summary']['sample_count']} ({out['summary']['sample_status']})")
    print(f"{'='*78}")
    base_m = out["metrics_by_mode"].get("shadow_v2_pit_base", {})
    print(f"  BASE ({out['base_mode']}): brier={base_m.get('brier_under_2_5')}  "
          f"logloss={base_m.get('logloss_1x2')}  mae={base_m.get('total_goals_mae')}")
    print(f"\n  Feature leaderboard (Δ vs base, negative=better for brier/logloss/MAE):")
    for f in out["feature_leaderboard"]:
        mode = f["mode_name"]
        d = out["delta_vs_base"].get(mode, {})
        print(f"  {f['feature']:<35} cov={f['sample_coverage']}  "
              f"Δbrier={d.get('brier_under_2_5')}  Δlogloss={d.get('logloss_1x2')}  "
              f"Δmae={d.get('total_goals_mae')}  → {f['recommendation']}")
    v = out["feature_recovery_verdict"]
    print(f"\n  recommended_features: {v['recommended_features']}")
    print(f"  candidate_features:   {v['candidate_features']}")
    print(f"  production_candidate_update_allowed: {v['production_candidate_update_allowed']}")
    print(f"  reason: {v['reason']}")
    for cs in out.get("case_studies", []):
        if cs.get("modes"):
            print(f"\n  Case study {cs['match_id']}:")
            for row in cs["modes"]:
                print(f"    {row['mode']:<18} λ_tot={row['feature_mode_lambda']}  "
                      f"u25={row['feature_mode_u25_prob']}  changed={row['decision_changed']}")
    print('='*78 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="PIT Feature Recovery Ablation (Phase 22)")
    ap.add_argument("--competition-scope", default="national_team")
    ap.add_argument("--min-ended-matches", type=int, default=100)
    ap.add_argument("--base-mode", default="shadow_v2_pit")
    ap.add_argument("--odds-bookmaker", default="1xBet")
    ap.add_argument("--case-study-match-id", type=int, default=_CASE_STUDY_DEFAULT)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(competition_scope=args.competition_scope,
              min_ended_matches=args.min_ended_matches,
              base_mode=args.base_mode,
              odds_bookmaker=args.odds_bookmaker,
              case_study_match_id=args.case_study_match_id,
              output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
