from types import SimpleNamespace

from backend.tools.evaluate_btts_forward_evidence import (
    PRODUCTION_ARM,
    SHADOW_ARM,
    build_report,
)


def _row(*, match_id: int, arm: str, direction: str, win: bool, probability: float,
         profit: float, clv: float, gated: bool = False, feature_snapshot_id: int | None = None):
    return SimpleNamespace(
        match_id=match_id,
        selector_arm=arm,
        direction=direction,
        entry_status="VALID",
        evidence_status="ELIGIBLE",
        closing_status="VALID",
        settlement_status="SETTLED",
        settlement_result="WIN" if win else "LOSS",
        profit_units=profit,
        clv=clv,
        model_probability=probability,
        is_gated=gated,
        entry_debug_json=(
            {"feature_snapshot_id": feature_snapshot_id}
            if feature_snapshot_id is not None else {}
        ),
        match=SimpleNamespace(league="Demo League"),
    )


def test_promotion_needs_paired_forward_evidence_and_all_strict_checks():
    rows = []
    for match_id in range(1, 301):
        direction = "Yes" if match_id <= 100 else "No"
        rows.append(_row(
            match_id=match_id, arm=SHADOW_ARM, direction=direction,
            win=True, probability=0.80, profit=0.90, clv=0.015,
        ))
        rows.append(_row(
            match_id=match_id, arm=PRODUCTION_ARM, direction=direction,
            win=True, probability=0.60, profit=0.10, clv=-0.010,
        ))

    report = build_report(rows)

    promotion = report["promotion_gate"]
    assert promotion["paired_settled"] == 300
    assert promotion["direction_counts"] == {"Yes": 100, "No": 200}
    assert promotion["eligible"] is True
    assert promotion["failed_checks"] == []


def test_gated_rows_are_excluded_by_default_and_missing_shadow_cannot_promote():
    production = _row(
        match_id=1, arm=PRODUCTION_ARM, direction="Yes", win=True,
        probability=0.60, profit=0.90, clv=0.01,
    )
    gated_shadow = _row(
        match_id=1, arm=SHADOW_ARM, direction="Yes", win=True,
        probability=0.80, profit=0.90, clv=0.02, gated=True,
    )

    report = build_report([production, gated_shadow])

    assert report["eligible_settled"] == 1
    assert report["promotion_gate"]["eligible"] is False
    assert "min_paired_settled" in report["promotion_gate"]["failed_checks"]


def test_shadow_bootstrap_rows_are_excluded_from_promotion_pairs():
    artifact = SimpleNamespace(
        id=1, arm=SHADOW_ARM, status="FROZEN", training_snapshot_last_id=100, n_training_samples=100,
    )
    rows = [
        _row(
            match_id=1, arm=SHADOW_ARM, direction="Yes", win=True,
            probability=0.8, profit=0.9, clv=0.01, feature_snapshot_id=100,
        ),
        _row(
            match_id=1, arm=PRODUCTION_ARM, direction="Yes", win=True,
            probability=0.6, profit=0.1, clv=0.0,
        ),
        _row(
            match_id=2, arm=SHADOW_ARM, direction="No", win=True,
            probability=0.8, profit=0.9, clv=0.01, feature_snapshot_id=101,
        ),
        _row(
            match_id=2, arm=PRODUCTION_ARM, direction="No", win=True,
            probability=0.6, profit=0.1, clv=0.0,
        ),
    ]

    report = build_report(rows, artifacts=[artifact])

    assert report["shadow_training"]["candidate_rows_excluded_as_bootstrap"] == 1
    assert report["promotion_gate"]["paired_settled"] == 1
