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
