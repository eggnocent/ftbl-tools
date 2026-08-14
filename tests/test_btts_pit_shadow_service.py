from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.prediction.btts_shadow_probability import ARM, FEATURE_VERSION, FIT_DATA_CONTRACT
from backend.models.database import Base, BttsPitFeatureSnapshot, Match
from backend.services.btts_pit_shadow_service import (
    capture_feature_snapshot,
    capture_shadow_entry_snapshot,
    fit_bootstrap_artifact,
    settle_feature_snapshots,
)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _poisson(yes=0.56):
    return {
        "p_btts": {"yes": yes},
        "gap_btts_pressures": {"home_pressure": 12.0, "away_pressure": 11.0},
    }


def _odds(when):
    return {
        "fetched_at": when.isoformat(),
        "btts": {"home_odds": 1.95, "away_odds": 1.90, "implied_yes": 0.49, "implied_no": 0.51},
    }


def test_feature_snapshot_is_immutable_and_settles_without_mutating_features():
    db = _session()
    kickoff = datetime(2026, 8, 12, 12, 0)
    match = Match(id=1, home_team="Home", away_team="Away", league="Demo", match_date=kickoff, status="scheduled")
    db.add(match)
    db.commit()

    first = capture_feature_snapshot(
        db, match=match, poisson_data=_poisson(), captured_at=kickoff - timedelta(hours=1),
    )
    repeated = capture_feature_snapshot(
        db, match=match, poisson_data=_poisson(0.80), captured_at=kickoff - timedelta(minutes=10),
    )
    assert repeated.id == first.id
    assert first.status == "VALID"
    assert first.poisson_yes == 0.56
    assert first.feature_version == FEATURE_VERSION
    assert first.source_contract == FIT_DATA_CONTRACT

    match.status, match.home_score, match.away_score = "finished", 1, 0
    db.commit()
    assert settle_feature_snapshots(db) == {"settled": 1}
    db.refresh(first)
    assert first.outcome_yes is False
    assert first.poisson_yes == 0.56
    db.close()


def test_feature_snapshot_freezes_xga_ownership_counterfactual_without_using_it():
    db = _session()
    kickoff = datetime(2026, 8, 12, 12, 0)
    match = Match(id=91, home_team="Home", away_team="Away", league="Demo", match_date=kickoff, status="scheduled")
    db.add(match)
    db.commit()
    poisson = {
        **_poisson(),
        "prediction_id": "prediction-91",
        "prediction_as_of": "2026-08-12T10:00:00+00:00",
        "lambda_home": 1.4,
        "lambda_away": 1.1,
        "p_btts_score_matrix": {"yes": 55.9, "no": 44.1},
        "p_btts_production": {
            "yes": 55.9, "no": 44.1,
            "score_matrix_probability": 55.9,
            "xga_effect": 0.0,
            "final_production_probability": 55.9,
        },
        "btts_probability_policy_version": "btts_score_matrix_no_lambda_gap_no_xga_reblend_v3",
        "btts_xga_ownership": {
            "xga_home": 1.4, "xga_away": 1.3,
            "xga_probability_owner": "UPSTREAM_LAMBDA",
            "production_effect": "NONE",
            "legacy_xga_signal_probability": 55.2,
            "legacy_xga_blend_triggered": True,
            "legacy_xga_blend_probability": 55.6,
            "legacy_xga_delta_pp": -0.3,
        },
    }

    snapshot = capture_feature_snapshot(
        db, match=match, poisson_data=poisson, captured_at=kickoff - timedelta(hours=1),
    )
    frozen = snapshot.debug_json["frozen_research"]
    assert frozen["prediction_id"] == "prediction-91"
    assert frozen["lambda_home"] == 1.4
    assert frozen["p_btts_score_matrix"]["yes"] == 55.9
    assert frozen["p_btts_production"]["xga_effect"] == 0.0
    assert frozen["xga_lineage"]["xga_probability_owner"] == "UPSTREAM_LAMBDA"
    assert frozen["legacy_xga_counterfactual"]["production_effect"] == "NONE"
    assert frozen["match_outcome"] is None
    db.close()


def test_bootstrap_artifact_excludes_its_training_rows_from_shadow_entries():
    db = _session()
    base = datetime(2026, 7, 1, 12, 0)
    for index in range(1, 101):
        kickoff = base + timedelta(days=index)
        db.add_all([
            Match(
                id=index, home_team=f"H{index}", away_team=f"A{index}", league="Demo",
                match_date=kickoff, status="finished", home_score=1, away_score=index % 2,
            ),
            BttsPitFeatureSnapshot(
                match_id=index, snapshot_at=kickoff - timedelta(hours=1), kickoff_at=kickoff,
                feature_version=FEATURE_VERSION, source_contract=FIT_DATA_CONTRACT,
                status="VALID", poisson_yes=0.45 + (index % 10) / 100,
                home_pressure=10.0 + index % 3, away_pressure=9.0 + index % 4,
                payload_hash=f"{index:064x}", outcome_yes=bool(index % 2),
                settlement_status="SETTLED", settled_at=kickoff,
            ),
        ])
    db.commit()
    artifact = fit_bootstrap_artifact(db)
    assert artifact is not None
    assert artifact.arm == ARM
    assert artifact.n_training_samples == 100

    kickoff = base + timedelta(days=102)
    match = Match(id=101, home_team="Future H", away_team="Future A", league="Demo", match_date=kickoff, status="scheduled")
    db.add(match)
    db.commit()
    snapshot = capture_feature_snapshot(
        db, match=match, poisson_data=_poisson(), captured_at=kickoff - timedelta(hours=1),
    )
    shadow = capture_shadow_entry_snapshot(
        db,
        match=match,
        production_result={"btts": {"gated": False, "gate_reasons": []}},
        market_odds=_odds(kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(hours=1),
    )
    assert shadow is not None
    assert shadow.selector_arm == ARM
    assert shadow.entry_debug_json["feature_snapshot_id"] == snapshot.id
    assert shadow.entry_debug_json["training_snapshot_last_id"] == artifact.training_snapshot_last_id
    db.close()
