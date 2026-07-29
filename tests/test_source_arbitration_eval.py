from __future__ import annotations

import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.core.eval.source_arbitration_eval import (
    ARBITRATION_MODES,
    build_five_mode_report,
    calibration_error,
    compute_mode_metrics,
    deterministic_bootstrap_ci,
    evaluate_promotion_gates,
    normalize_probabilities,
)


def _record(
    match_id: int,
    mode: str,
    *,
    probabilities: dict | None = None,
    tier: str = "A",
    source_influenced: bool = True,
    home_score: int | None = 2,
    away_score: int | None = 0,
    excluded: bool = False,
    violations: list | None = None,
) -> dict:
    return {
        "evaluation_group_id": f"group-{match_id}",
        "match_id": match_id,
        "mode": mode,
        "policy_version": "team_stats_source_policy_v2",
        "tier": tier,
        "canonical_input_json": {
            "tier": tier,
            "competition": "Premier League",
        },
        "source_provenance_json": {
            "source_influenced": source_influenced,
            "family_sources": (
                {"overall_xg": "whoscored"} if source_influenced else {}
            ),
            "selection_reasons": (
                {
                    "overall_xg": (
                        "PAIR_COHERENT_FALLBACK:TIER_A:overall_xg:whoscored"
                    )
                }
                if source_influenced
                else {}
            ),
            "metrics": (
                {"xg_for_pm": {"disagreement": 0.12}}
                if source_influenced
                else {}
            ),
        },
        "lambda_home": 1.5,
        "lambda_away": 1.0,
        "probabilities_json": probabilities
        or {
            "home_win": 0.7,
            "draw": 0.2,
            "away_win": 0.1,
            "under_2_5": 0.6,
            "btts_yes": 0.3,
        },
        "validity_label": "FORWARD_VALID_SOURCE_ARBITRATION",
        "excluded_from_metrics": excluded,
        "exclusion_reason": "TEST_EXCLUSION" if excluded else None,
        "invariant_violations_json": violations or [],
        "home_score": home_score,
        "away_score": away_score,
    }


def _five_mode_records(
    n: int,
    *,
    resolved_probabilities: dict | None = None,
) -> list[dict]:
    baseline = {
        "home_win": 0.4,
        "draw": 0.3,
        "away_win": 0.3,
        "under_2_5": 0.5,
        "btts_yes": 0.5,
    }
    candidate = resolved_probabilities or {
        "home_win": 0.8,
        "draw": 0.1,
        "away_win": 0.1,
        "under_2_5": 0.8,
        "btts_yes": 0.2,
    }
    rows = []
    for index in range(n):
        tier = ("A", "B", "C")[index % 3]
        for mode in ARBITRATION_MODES:
            probabilities = candidate if mode == "resolved_hybrid" else baseline
            rows.append(
                _record(
                    index + 1,
                    mode,
                    probabilities=probabilities,
                    tier=tier,
                    source_influenced=(mode == "resolved_hybrid"),
                )
            )
    return rows


def test_probability_normalization_accepts_nested_engine_shape():
    normalized = normalize_probabilities(
        {
            "markets": {
                "totals": {"over_2_5": 0.4},
                "btts": {"no": 0.45},
            },
            "1x2": {"home": 0.5, "draw": 0.3, "away": 0.2},
        }
    )

    assert normalized == {
        "home_win": 0.5,
        "draw": 0.3,
        "away_win": 0.2,
        "under_2_5": pytest.approx(0.6),
        "btts_yes": pytest.approx(0.55),
    }


def test_probability_normalization_keeps_ensemble_percent_scale_below_one():
    normalized = normalize_probabilities(
        {
            "p1x2": {"home": 96.5, "draw": 2.9, "away": 0.6},
            "p_btts": {"yes": 0.8, "no": 99.2},
            "ou_table": {"2.5": 0.7},
        }
    )

    assert normalized == {
        "home_win": pytest.approx(0.965),
        "draw": pytest.approx(0.029),
        "away_win": pytest.approx(0.006),
        "under_2_5": pytest.approx(0.993),
        "btts_yes": pytest.approx(0.008),
    }
    assert sum(
        normalized[key] for key in ("home_win", "draw", "away_win")
    ) == pytest.approx(1.0)


def test_mode_metrics_known_values():
    metrics = compute_mode_metrics([_record(1, "legacy_current")])

    expected_brier = ((0.7 - 1) ** 2 + 0.2**2 + 0.1**2) / 3
    assert metrics["n_settled"] == 1
    assert metrics["log_loss_1x2"] == pytest.approx(-math.log(0.7))
    assert metrics["brier_1x2"] == pytest.approx(expected_brier, abs=1e-6)
    assert metrics["log_loss_under_2_5"] == pytest.approx(-math.log(0.6))
    assert metrics["brier_under_2_5"] == pytest.approx(0.16)
    assert metrics["log_loss_btts"] == pytest.approx(-math.log(0.7))
    assert metrics["brier_btts"] == pytest.approx(0.09)
    assert metrics["goals_mae"] == pytest.approx(0.5)
    assert metrics["goals_rmse"] == pytest.approx(0.5)


def test_metrics_exclude_marked_rows_but_account_for_reason():
    metrics = compute_mode_metrics(
        [
            _record(1, "legacy_current"),
            _record(2, "legacy_current", excluded=True),
        ]
    )

    assert metrics["n_input"] == 2
    assert metrics["n_eligible"] == 1
    assert metrics["n_excluded"] == 1
    assert metrics["exclusion_reasons"] == {"TEST_EXCLUSION": 1}


def test_calibration_error_known_single_bin():
    result = calibration_error([0.8, 0.8], [1.0, 1.0])

    assert result["ece"] == pytest.approx(0.2)
    assert result["mce"] == pytest.approx(0.2)


def test_bootstrap_ci_is_deterministic_and_local():
    first = deterministic_bootstrap_ci(
        [-0.3, -0.2, -0.1], samples=250, seed=17
    )
    second = deterministic_bootstrap_ci(
        [-0.3, -0.2, -0.1], samples=250, seed=17
    )

    assert first == second
    assert first["upper"] <= 0
    assert first["mean"] == pytest.approx(-0.2)


def test_report_uses_only_complete_settled_nonexcluded_pairs():
    rows = _five_mode_records(3)
    rows = [
        row
        for row in rows
        if not (row["match_id"] == 2 and row["mode"] == "naive_both")
    ]
    for row in rows:
        if row["match_id"] == 3 and row["mode"] == "sofascore_only":
            row["excluded_from_metrics"] = True
            row["exclusion_reason"] = "PIT_VIOLATION"

    report = build_five_mode_report(rows, bootstrap_samples=50)

    universe = report["match_universe"]
    assert universe["complete_paired_groups"] == 1
    assert universe["groups_missing_modes"] == 1
    assert universe["groups_excluded"] == 1
    # Per-mode metrics retain rows whose own provider is available.  The
    # promotion comparison below is still strictly pairwise against the
    # baseline, so the excluded SofaScore row cannot enter that comparison.
    assert report["metrics_by_mode"]["legacy_current"]["n_settled"] == 2
    assert report["metrics_by_mode"]["whoscored_only"]["n_settled"] == 2
    assert report["metrics_by_mode"]["sofascore_only"]["n_settled"] == 1
    assert report["metrics_by_mode"]["resolved_hybrid"]["n_settled"] == 2
    assert report["metrics_by_mode"]["naive_both"]["n_settled"] == 2
    assert report["pairwise_sample_by_mode"]["sofascore_only"] == {
        "baseline": 1,
        "candidate": 1,
    }
    assert report["pairwise_sample_by_mode"]["resolved_hybrid"] == {
        "baseline": 2,
        "candidate": 2,
    }
    assert (
        report["paired_comparisons_vs_legacy"]["resolved_hybrid"][
            "n_log_loss_pairs"
        ]
        == 2
    )
    naive = report["paired_comparisons_vs_legacy"]["naive_both"]
    assert naive["diagnostic_only"] is True
    assert naive["promotable"] is False
    assert "A" in report["metrics_by_tier"]
    assert "Premier League" in report["metrics_by_competition"]
    operational = report["operational_breakdown"]
    assert operational["source_coverage"]["selected_source_counts"] == {
        "whoscored": 2
    }
    assert operational["mode_availability"] == {"AVAILABLE": 2}
    assert operational["disagreement_buckets"] == {"0.10-0.25": 2}


def test_report_deduplicates_reruns_by_match_and_policy_using_latest_snapshot():
    original = _five_mode_records(1)
    original_at = datetime(2026, 7, 20, 10, 0)
    for row in original:
        row["snapshot_at"] = original_at

    rerun = []
    for row in original:
        newer = dict(row)
        newer["evaluation_group_id"] = "group-1-rerun"
        newer["snapshot_at"] = (
            original_at.replace(tzinfo=timezone.utc) + timedelta(minutes=5)
        )
        rerun.append(newer)

    report = build_five_mode_report(
        original + rerun,
        bootstrap_samples=20,
    )

    universe = report["match_universe"]
    assert universe["contract_complete_groups"] == 2
    assert universe["selected_match_groups"] == 1
    assert universe["duplicate_forecast_groups_suppressed"] == 1
    assert report["metrics_by_mode"]["legacy_current"]["n_settled"] == 1
    assert report["pairwise_sample_by_mode"]["resolved_hybrid"] == {
        "baseline": 1,
        "candidate": 1,
    }


def test_report_prefers_pre_kickoff_group_over_later_invalid_rerun():
    kickoff = datetime(2026, 7, 20, 12, 0)
    valid = _five_mode_records(1)
    for row in valid:
        row["snapshot_at"] = kickoff - timedelta(hours=2)
        row["kickoff_at"] = kickoff

    invalid_rerun = []
    for row in valid:
        later = dict(row)
        later["evaluation_group_id"] = "group-1-post-kickoff"
        later["snapshot_at"] = kickoff
        later["excluded_from_metrics"] = True
        later["exclusion_reason"] = "NOT_STRICTLY_PRE_KICKOFF"
        invalid_rerun.append(later)

    report = build_five_mode_report(
        valid + invalid_rerun,
        bootstrap_samples=20,
    )

    universe = report["match_universe"]
    assert universe["contract_complete_groups"] == 2
    assert universe["selected_strict_pre_kickoff_groups"] == 1
    assert universe["groups_excluded"] == 0
    assert (
        report["paired_comparisons_vs_legacy"]["resolved_hybrid"]
        ["n_log_loss_pairs"]
        == 1
    )


def test_calibration_gate_uses_same_pairwise_universe_for_baseline():
    rows = []
    baseline_probabilities = {
        "home_win": 0.9,
        "draw": 0.05,
        "away_win": 0.05,
    }
    candidate_probabilities = {
        "home_win": 0.8,
        "draw": 0.1,
        "away_win": 0.1,
    }
    for match_id in range(1, 151):
        for mode in ARBITRATION_MODES:
            rows.append(
                _record(
                    match_id,
                    mode,
                    probabilities=(
                        candidate_probabilities
                        if mode == "resolved_hybrid"
                        else baseline_probabilities
                    ),
                    tier=("A", "B", "C")[(match_id - 1) % 3],
                    source_influenced=mode == "resolved_hybrid",
                )
            )

    wrong_baseline = {
        "home_win": 0.01,
        "draw": 0.01,
        "away_win": 0.98,
    }
    for match_id in range(151, 1151):
        for mode in ARBITRATION_MODES:
            row = _record(
                match_id,
                mode,
                probabilities=wrong_baseline,
                tier=("A", "B", "C")[(match_id - 1) % 3],
                source_influenced=mode == "resolved_hybrid",
                excluded=mode == "resolved_hybrid",
            )
            if mode == "resolved_hybrid":
                row["exclusion_reason"] = "MODE_SOURCE_UNAVAILABLE"
            rows.append(row)

    report = build_five_mode_report(rows, bootstrap_samples=20)
    calibration_gate = report["promotion_gate"]["gates"]["calibration"]

    assert calibration_gate["actual"]["baseline_ece"] == pytest.approx(0.1)
    assert calibration_gate["actual"]["candidate_ece"] == pytest.approx(0.2)
    assert calibration_gate["passed"] is False


def test_mixed_policy_versions_can_never_clear_promotion_gate():
    rows = []
    for policy_version in ("policy-v1", "policy-v2", "policy-v3"):
        policy_rows = _five_mode_records(
            51,
            resolved_probabilities={
                "home_win": 0.99,
                "draw": 0.005,
                "away_win": 0.005,
                "under_2_5": 0.99,
                "btts_yes": 0.01,
            },
        )
        for row in policy_rows:
            row["policy_version"] = policy_version
            row["evaluation_group_id"] = (
                f"{policy_version}-{row['evaluation_group_id']}"
            )
        rows.extend(policy_rows)

    report = build_five_mode_report(rows, bootstrap_samples=50)
    gate = report["promotion_gate"]

    assert (
        report["paired_comparisons_vs_legacy"]["resolved_hybrid"]
        ["n_log_loss_pairs"]
        == 153
    )
    assert gate["decision"] == "HOLD"
    assert gate["blockers"] == ["single_policy_version"]
    assert gate["gates"]["single_policy_version"]["actual"] == [
        "policy-v1",
        "policy-v2",
        "policy-v3",
    ]


def test_mixed_evaluation_engines_can_never_clear_promotion_gate():
    rows = _five_mode_records(150)
    for row in rows:
        row["source_provenance_json"]["evaluation_engine"] = (
            "engine-v1" if row["match_id"] <= 75 else "engine-v2"
        )

    report = build_five_mode_report(rows, bootstrap_samples=50)
    gate = report["promotion_gate"]

    assert gate["decision"] == "HOLD"
    assert gate["blockers"] == ["single_evaluation_engine"]
    assert report["evaluation_engines"] == ["engine-v1", "engine-v2"]


def test_scheduled_match_is_not_scored_even_when_scores_are_present():
    row = _record(1, "legacy_current")
    row["match_status"] = "scheduled"

    metrics = compute_mode_metrics([row])

    assert metrics["n_eligible"] == 1
    assert metrics["n_settled"] == 0
    assert metrics["log_loss_1x2"] is None


def test_full_evidence_report_clears_statistical_gates_only_for_manual_review():
    report = build_five_mode_report(
        _five_mode_records(150),
        bootstrap_samples=100,
    )

    gate = report["promotion_gate"]
    assert gate["eligible_for_manual_approval"] is True
    assert gate["automatic_promotion_allowed"] is False
    assert gate["blockers"] == []
    assert gate["gates"]["minimum_source_influenced_per_tier"]["actual"] == {
        "A": 50,
        "B": 50,
        "C": 50,
    }


def test_promotion_gate_boundary_and_policy_guards():
    passing = dict(
        n_paired=100,
        mean_delta_log_loss=-0.02,
        mean_delta_brier=-0.01,
        paired_win_rate=0.56,
        bootstrap_ci_upper=0.0,
        candidate_ece=0.08,
        baseline_ece=0.075,
        source_influenced_by_tier={"A": 50, "B": 50, "C": 50},
        policy_violation_count=0,
        mean_delta_log_loss_by_tier={"A": -0.02, "B": -0.03, "C": 0.01},
    )

    assert evaluate_promotion_gates(**passing)["eligible_for_manual_approval"]

    win_rate_failure = evaluate_promotion_gates(
        **{**passing, "paired_win_rate": 0.55}
    )
    assert "paired_win_rate" in win_rate_failure["blockers"]

    violation_failure = evaluate_promotion_gates(
        **{**passing, "policy_violation_count": 1}
    )
    assert "zero_policy_violations" in violation_failure["blockers"]

    tier_failure = evaluate_promotion_gates(
        **{
            **passing,
            "mean_delta_log_loss_by_tier": {
                "A": -0.02,
                "B": 0.011,
                "C": -0.01,
            },
        }
    )
    assert "no_tier_regression" in tier_failure["blockers"]


def test_calibration_gate_rejects_material_regression():
    gate = evaluate_promotion_gates(
        n_paired=100,
        mean_delta_log_loss=-0.03,
        mean_delta_brier=-0.02,
        paired_win_rate=0.6,
        bootstrap_ci_upper=-0.001,
        candidate_ece=0.08,
        baseline_ece=0.05,
        source_influenced_by_tier={"A": 50, "B": 50, "C": 50},
        policy_violation_count=0,
        mean_delta_log_loss_by_tier={"A": -0.01, "B": -0.01, "C": -0.01},
    )

    assert "calibration" in gate["blockers"]
