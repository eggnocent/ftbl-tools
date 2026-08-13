"""Case 5 scientific evaluation and fail-closed rollout contracts."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.core.eval.deepseek_case5 import (
    EvaluationThresholds, bootstrap_interval, build_evaluation_report, canonical_treatment,
    deterministic_canary_assignment, eligibility_reason, policy_effect, promotion_gate,
    treatment_has_drift, walk_forward_splits,
)
from backend.services.deepseek_evaluation_service import manual_transition, revert_for_drift


def _treatment(**overrides):
    base = dict(provider="deepseek", model="deepseek-chat", model_fingerprint="fp-a", prompt_version="p1",
                schema_version="s1", policy_version="policy1", evidence_mode="full", odds_mode="include",
                thinking_mode=True, feature_snapshot_version="features1", market_policy_version="market1",
                created_at="2026-01-01T00:00:00Z")
    base.update(overrides)
    return canonical_treatment(**base)


def _row(treatment, index=0, **overrides):
    kickoff = datetime(2026, 1, 1) + timedelta(days=index)
    base = {
        "match_id": index, "generated_at": kickoff - timedelta(hours=2), "kickoff_at": kickoff,
        "treatment_identity": treatment, "snapshot_point_in_time_valid": True, "lookahead_violation": False,
        "evaluation_eligible": True, "outcome": "Home" if index % 3 == 0 else "Draw" if index % 3 == 1 else "Away",
        "python_probabilities": {"home": .55, "draw": .25, "away": .20}, "llm_signal": "agree" if index % 2 else "disagree",
        "league": "League A", "competition_scope": "domestic", "season": "2025/26",
    }
    base.update(overrides)
    return base


def test_treatment_version_isolation_and_drift():
    original = _treatment()
    changed = _treatment(prompt_version="p2")
    assert original["treatment_id"] != changed["treatment_id"]
    assert treatment_has_drift(original, changed)
    assert original["created_at"] != _treatment(created_at="2026-01-02T00:00:00Z")["created_at"]
    assert original["treatment_id"] == _treatment(created_at="2026-01-02T00:00:00Z")["treatment_id"]


def test_evidence_mode_and_odds_mode_are_material_treatment_boundaries():
    full = _treatment(evidence_mode="full", odds_mode="include")
    context = _treatment(evidence_mode="context_only", odds_mode="include")
    blinded = _treatment(evidence_mode="full", odds_mode="blinded")
    assert len({full["treatment_id"], context["treatment_id"], blinded["treatment_id"]}) == 3


def test_pit_and_lookahead_rows_are_excluded():
    treatment = _treatment()
    invalid = _row(treatment, generated_at=datetime(2026, 1, 2), kickoff_at=datetime(2026, 1, 1))
    assert eligibility_reason(invalid, treatment["treatment_id"]) == "PREDICTION_NOT_PRE_EVENT"
    lookahead = _row(treatment, lookahead_violation=True)
    assert eligibility_reason(lookahead, treatment["treatment_id"]) == "LOOKAHEAD_VIOLATION"


def test_insufficient_sample_and_small_positive_roi_do_not_pass():
    treatment = _treatment(); rows = [_row(treatment, i) for i in range(23)]
    economics = [{"treatment_identity": treatment, "evaluation_eligible": True, "lookahead_violation": False,
                  "realized_net_return": .08, "settlement": "win", "quoted_odds": 2., "stake": 1.}
                 for _ in range(23)]
    report = build_evaluation_report(treatment=treatment, prediction_rows=rows, economic_rows=economics)
    gate = promotion_gate(report)
    assert gate["decision"] == "INSUFFICIENT_EVIDENCE"
    assert gate["automatic_promotion"] is False


def test_integrity_and_lookahead_block_promotion():
    treatment = _treatment(); rows = [_row(treatment, i) for i in range(510)]
    rows[0]["snapshot_point_in_time_valid"] = False
    report = build_evaluation_report(treatment=treatment, prediction_rows=rows)
    gate = promotion_gate(report)
    assert gate["decision"] == "FAIL"
    assert "DATA_INTEGRITY" in gate["failures"]
    rows[0]["snapshot_point_in_time_valid"] = True; rows[0]["lookahead_violation"] = True
    report = build_evaluation_report(treatment=treatment, prediction_rows=rows)
    assert "LOOKAHEAD_VIOLATION" in promotion_gate(report)["failures"]


def test_calibration_degradation_is_non_inferiority_failure():
    treatment = _treatment(); rows = [_row(treatment, i) for i in range(510)]
    report = build_evaluation_report(treatment=treatment, prediction_rows=rows)
    baseline = {"log_loss": 0.1, "brier": 0.1, "ece": 0.0}
    gate = promotion_gate(report, baseline_predictive=baseline)
    assert gate["decision"] == "FAIL"
    assert "CALIBRATION_NON_INFERIORITY" in gate["failures"]


def test_walk_forward_isolation_never_trains_on_future_data():
    treatment = _treatment(); rows = [_row(treatment, i) for i in range(12)]
    folds = walk_forward_splits(rows, min_train=4, validation_size=2, test_size=2)
    assert folds
    for fold in folds:
        assert max(rows[i]["kickoff_at"] for i in fold.train_indices) < min(rows[i]["kickoff_at"] for i in fold.test_indices)
        assert not set(fold.train_indices) & set(fold.test_indices)


def test_walk_forward_rejects_repeated_match_observations_and_timestamp_overlap():
    treatment = _treatment()
    repeated = [_row(treatment, i) for i in range(8)]
    repeated.append(_row(treatment, 1))
    with pytest.raises(ValueError, match="WALK_FORWARD_DUPLICATE_MATCH_OBSERVATION"):
        walk_forward_splits(repeated, min_train=4, validation_size=2, test_size=2)

    rows = [_row(treatment, i) for i in range(8)]
    # A same-kickoff batch is kept entirely on one side of each fold boundary.
    rows[4]["kickoff_at"] = rows[3]["kickoff_at"]
    folds = walk_forward_splits(rows, min_train=4, validation_size=2, test_size=2)
    assert folds
    for fold in folds:
        assert max(rows[i]["kickoff_at"] for i in fold.train_indices) < min(rows[i]["kickoff_at"] for i in fold.validation_indices)
        assert max(rows[i]["kickoff_at"] for i in fold.validation_indices) < min(rows[i]["kickoff_at"] for i in fold.test_indices)


def test_policy_effect_manual_state_and_kill_switch_fall_back_to_python_only():
    treatment = _treatment(); tid = treatment["treatment_id"]
    assert policy_effect(state="SHADOW", kill_switch_active=False, treatment_id=tid, approved_treatment_id=tid)["policy_effect"] == "PYTHON_ONLY"
    assert policy_effect(state="FULL", kill_switch_active=True, treatment_id=tid, approved_treatment_id=tid)["reason"] == "KILL_SWITCH_ACTIVE"
    assert policy_effect(state="FULL", kill_switch_active=False, treatment_id=tid, approved_treatment_id="other")["reason"] == "TREATMENT_REVALIDATION_REQUIRED"


def test_manual_promotion_required_and_drift_resets_approval():
    class _Db:
        def add(self, value): pass
    treatment = _treatment(); row = SimpleNamespace(treatment_id=treatment["treatment_id"], identity_json=treatment,
                                                      state="ELIGIBLE_FOR_REVIEW", approved_treatment_id=None,
                                                      kill_switch_active=False, state_reason=None)
    with pytest.raises(ValueError, match="PASS_EVIDENCE_REQUIRED"):
        manual_transition(_Db(), row, target_state="CANARY_APPROVED", actor="operator", reason="review", gate_decision="FAIL")
    manual_transition(_Db(), row, target_state="CANARY_APPROVED", actor="operator", reason="review", gate_decision="PASS")
    assert row.approved_treatment_id == treatment["treatment_id"]
    assert revert_for_drift(_Db(), row, _treatment(prompt_version="p2"), reason="prompt changed") is True
    assert row.state == "REVALIDATION_REQUIRED"
    assert row.approved_treatment_id is None


def test_deterministic_canary_and_control_treatment_separation():
    one = deterministic_canary_assignment("match-42", 50, salt="fixed", assignment_version="v1")
    two = deterministic_canary_assignment("match-42", 50, salt="fixed", assignment_version="v1")
    assert one == two
    assert one["assignment_salt"] == "fixed"
    assert deterministic_canary_assignment("match-42", 0, salt="fixed")["assigned"] is False


def test_context_full_and_odds_blinded_are_distinct_treatments():
    full = _treatment(evidence_mode="full", odds_mode="include")
    context = _treatment(evidence_mode="context_only", odds_mode="include")
    blinded = _treatment(evidence_mode="full", odds_mode="blinded")
    assert len({full["treatment_id"], context["treatment_id"], blinded["treatment_id"]}) == 3


def test_multiple_testing_metadata_and_signal_uncertainty_are_present():
    treatment = _treatment(); report = build_evaluation_report(treatment=treatment, prediction_rows=[_row(treatment, i) for i in range(9)])
    assert report["multiple_testing"]["promotion_metrics_fixed_before_analysis"]
    cohort = report["conditional_incremental_value"][0]
    assert cohort["uncertainty_interval_actual_rate"]["method"] == "Wilson 95%"
    assert report["predictive"]["brier"] is not None
    assert "risk_adjusted_confidence" not in str(report["predictive"])


def test_evidence_v2_regimes_are_reported_separately_not_pooled():
    treatment = _treatment(evidence_mode="grounded_context_v2", odds_mode="blinded")
    rows = [
        _row(treatment, 1, llm_signal="support", evidence_regime="corroborative_only"),
        _row(treatment, 2, llm_signal="oppose", evidence_regime="novel_context_present"),
        _row(treatment, 3, llm_signal="neutral", evidence_regime="novel_context_present"),
        _row(treatment, 4, llm_signal="unavailable", evidence_regime="unavailable"),
    ]
    report = build_evaluation_report(treatment=treatment, prediction_rows=rows)
    assert report["evidence_regime_segmentation"] == {
        "corroborative_only": {"n": 1, "exploratory": True},
        "novel_context_present": {"n": 1, "exploratory": True},
        "neutral": {"n": 1, "exploratory": True},
        "unavailable": {"n": 1, "exploratory": True},
    }


def test_evaluator_prefers_exact_production_canary_ledger_over_legacy_counterfactual(monkeypatch):
    from backend.tools import evaluate_deepseek_treatments as evaluator

    treatment = _treatment(evidence_mode="grounded_context_v2", odds_mode="blinded")
    canary_row = _row(
        treatment,
        evidence_regime="corroborative_only",
        llm_signal="support",
    )

    class _DB:
        def close(self):
            return None

    monkeypatch.setattr(evaluator, "SessionLocal", lambda: _DB())
    monkeypatch.setattr(
        evaluator,
        "_production_canary_rows",
        lambda db, treatment_id: (treatment, [canary_row], [], [], []),
    )
    monkeypatch.setattr(
        evaluator,
        "_prediction_rows",
        lambda db, treatment_id: (_ for _ in ()).throw(
            AssertionError("legacy counterfactual must not precede exact canary observations")
        ),
    )
    monkeypatch.setattr(evaluator, "_runtime_rows", lambda db, treatment_id: [])

    report = evaluator.evaluate(treatment["treatment_id"])

    assert report["treatment"]["evidence_mode"] == "grounded_context_v2"
    assert report["evidence_regime_segmentation"]["corroborative_only"]["n"] == 1


def test_bootstrap_is_deterministic_and_economic_is_settlement_aware():
    assert bootstrap_interval([1., -1., .5], seed=7, iterations=50) == bootstrap_interval([1., -1., .5], seed=7, iterations=50)
    treatment = _treatment()
    economics = [{"treatment_identity": treatment, "evaluation_eligible": True, "lookahead_violation": False,
                  "realized_net_return": amount, "settlement": settlement, "quoted_odds": 2., "stake": 1., "market": "asian_handicap",
                  "settlement_class": "quarter", "canonical_ev": .02, "price_edge": .03, "line": -0.25, "llm_assessment": "support"}
                 for amount, settlement in ((1., "win"), (.5, "half_win"), (0., "push"), (-.5, "half_loss"), (-1., "loss"))]
    report = build_evaluation_report(treatment=treatment, prediction_rows=[_row(treatment, i) for i in range(3)], economic_rows=economics)
    assert report["economic"]["settlement_counts"] == {"win": 1, "half_win": 1, "push": 1, "half_loss": 1, "loss": 1}
    assert report["economic"]["clv"]["status"] == "UNAVAILABLE_NOT_FABRICATED"
    assert report["case2_exact_candidate_analysis"][0]["economic"]["n_bets"] == 5
