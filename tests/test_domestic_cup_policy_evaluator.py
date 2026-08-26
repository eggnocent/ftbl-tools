import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.domestic_cup_policy_evaluator import (
    evaluate_policy_evidence,
)


METRICS = (
    "poisson_nll",
    "goal_mae",
    "brier_1x2",
    "log_loss_1x2",
    "brier_btts",
    "brier_over25",
)


def _rows(*, candidate_delta: float = -0.1) -> list[dict]:
    competitions = ("FA Cup", "Copa do Brasil", "Copa del Rey")
    states = (
        "SINGLE_LEG",
        "TWO_LEG_FIRST",
        "TWO_LEG_SECOND_LEVEL",
    )
    rows = []
    for index in range(180):
        control = {metric: 1.0 for metric in METRICS}
        candidate = {metric: 1.0 + candidate_delta for metric in METRICS}
        rows.append({
            "match_id": 50000 + index,
            "competition_key": competitions[index % len(competitions)],
            "input_scope": {
                "domestic_cup": True,
                "mode": "active",
                "evidence_mode": "FORWARD_PIT",
                "home": {"pyramid_level": 1, "scope_source": "PARENT_LEAGUE"},
                "away": {"pyramid_level": 2, "scope_source": "PARENT_LEAGUE"},
            },
            "match_state": {
                "tie_state": states[index % len(states)],
                "venue_mode": "NEUTRAL" if index % 2 else "HOME",
                "resolution_status": "READY",
                "evidence_mode": "FORWARD_PIT",
            },
            "metrics": {
                "control": control,
                "strength": dict(candidate),
                "match_state": dict(candidate),
                "joint": dict(candidate),
            },
        })
    return rows


def test_conservative_gate_opens_components_only_with_forward_improvement():
    report = evaluate_policy_evidence(
        _rows(),
        bootstrap_samples=250,
        random_seed=17,
    )

    assert report["status"] == "CANARY_READY"
    assert report["components"]["strength"]["eligible_for_canary"] is True
    assert report["components"]["match_state"]["eligible_for_canary"] is True
    assert report["components"]["joint"]["eligible_for_canary"] is True
    assert report["components"]["strength"]["bootstrap_ci95"]["poisson_nll"][1] <= 0
    assert report["components"]["match_state"]["factor_gate"]["passed"] is True


def test_primary_metric_regression_keeps_all_components_blocked():
    report = evaluate_policy_evidence(
        _rows(candidate_delta=0.1),
        bootstrap_samples=250,
        random_seed=17,
    )

    assert report["status"] == "INSUFFICIENT_FORWARD_EVIDENCE"
    assert all(
        component["eligible_for_canary"] is False
        for component in report["components"].values()
    )
    assert "PRIMARY_METRIC_CI_NOT_SAFE" in report["components"]["joint"]["reason_codes"]


def test_reconstructed_or_unresolved_rows_never_count_as_forward_evidence():
    rows = _rows()
    for row in rows:
        row["input_scope"]["evidence_mode"] = "RECONSTRUCTED"
        row["match_state"]["resolution_status"] = "PARTIAL"

    report = evaluate_policy_evidence(rows, bootstrap_samples=100, random_seed=19)

    assert report["status"] == "INSUFFICIENT_FORWARD_EVIDENCE"
    assert all(
        component["settled_snapshots"] == 0
        for component in report["components"].values()
    )
    assert all(
        component["rejected_non_forward"] == len(rows)
        for component in report["components"].values()
    )
    assert all(
        "FORWARD_PIT_SCOPE_GATE_FAILED" in component["reason_codes"]
        for component in report["components"].values()
    )
