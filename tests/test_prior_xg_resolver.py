from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.prediction.prior_xg_resolver import (
    FEATURE_KEYS,
    MODEL_VERSION,
    _training_rows,
    materialize_estimates,
    native_xg_rates,
)
from backend.models.database import Base, Match, TeamStats, TeamXgEstimate
from backend.services.prediction_service import PredictionService


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _native_row(name: str, xg: float, xga: float) -> TeamStats:
    return TeamStats(
        team_name=name, league="Demo", season="2024", matches_played=30,
        xg_per_match=xg, xga_per_match=xga,
        # The estimator's allowed, non-goal feature contract.
        avg_shots=11.0 + xg, avg_shots_on_target=4.0, big_chances_created_pm=1.5,
        avg_possession=50.0, tackles_pm=12.0, interceptions_pm=8.0,
        clearances_pm=16.0, ppda=10.0,
    )


def test_native_resolution_rejects_known_generic_goal_proxy_and_keeps_sofascore_native():
    row = TeamStats(
        team_name="A", league="Demo", season="2024", matches_played=20,
        xg_per_match=1.2, xga_per_match=0.9,
        avg_goals_for=1.2, avg_goals_against=0.9,
        sc_xg_per_match=1.4, sc_xga_per_match=1.1,
    )
    rates, source = native_xg_rates(row)
    assert source == "native_sofascore"
    assert rates["xg_per_match"] == 1.4


def test_materialized_estimate_uses_non_goal_features_and_covers_missing_native_row():
    db = _db()
    db.add_all([_native_row(f"N{i}", 0.8 + i * 0.02, 1.0 + i * 0.015) for i in range(25)])
    missing = TeamStats(
        team_name="Missing", league="Demo", season="2024", matches_played=30,
        avg_shots=13.0, avg_shots_on_target=4.5, big_chances_created_pm=2.0,
        avg_possession=52.0, tackles_pm=11.0, interceptions_pm=7.0,
        clearances_pm=15.0, ppda=9.0,
        # Deliberately extreme goals: changing them must not influence output.
        avg_goals_for=9.9, avg_goals_against=0.1,
    )
    db.add(missing)
    db.commit()

    report = materialize_estimates(db, seasons={"2024"})
    db.commit()
    estimate = db.query(TeamXgEstimate).filter_by(team_stats_id=missing.id, model_version=MODEL_VERSION).one()
    assert report["calibrated"] == 1
    assert estimate.source == "calibrated_non_goal_v1"
    assert estimate.confidence_haircut == 0.08
    assert estimate.provenance_json["feature_keys"] == list(FEATURE_KEYS)
    assert not {"goals_for", "goals_against", "clean_sheet_pct"} & set(FEATURE_KEYS)


def test_prediction_uses_estimate_only_as_prior_baseline_and_never_goal_proxy():
    db = _db()
    prior = TeamStats(team_name="A", league="Demo", season="2024-2025", matches_played=30)
    db.add(prior)
    db.commit()
    db.add(TeamXgEstimate(
        team_stats_id=prior.id, league="Demo", season="2024-2025", team_name="A",
        xg_per_match=1.4, xga_per_match=1.1, xg_home_pm=1.4, xga_home_pm=1.1,
        xg_away_pm=1.4, xga_away_pm=1.1, source="calibrated_non_goal_v1",
        confidence_haircut=0.08, model_version=MODEL_VERSION,
        training_cutoff_season="2025-2026", training_rows=25,
        provenance_json={"policy": "non_goal_prior_xg_v1"},
    ))
    target = Match(
        id=10, league="Demo", season="2025-2026", status="scheduled",
        match_date=datetime(2025, 7, 10), home_team="A", away_team="B",
    )
    db.add(target)
    db.commit()
    service = PredictionService(db, read_season="2025-2026")
    # Goals cannot become xG during the pre-blend fallback anymore.
    assert service._apply_goals_fallback({"avg_goals_for": 4.0, "avg_goals_against": 0.2}).get("xg_per_match") is None
    out = service._blend_one_early_season_stats(
        {"stats_source": "Demo", "avg_goals_for": 4.0, "avg_goals_against": 0.2}, target, "A", None,
    )
    assert out["xg_per_match"] == 1.4
    assert out["seasonal_blend"]["prior_source"] == "team_prior_non_goal_estimate"
    assert out["seasonal_blend"]["prior_xg"]["estimated"] is True
    assert out["xg_estimate_confidence_haircut"] == 0.08


def test_training_cutoff_excludes_season_that_has_not_ended_before_target_season():
    db = _db()
    finished_calendar = _native_row("Calendar", 1.2, 1.1)
    active_european = _native_row("European", 1.4, 1.0)
    active_european.season = "2025-2026"
    db.add_all([finished_calendar, active_european])
    db.commit()
    # Calendar-2026 starts on 1 Jan.  European 2025-26 ends in June 2026 and
    # therefore cannot be a training row for that target season.
    assert [row.team_name for row in _training_rows(db, "2026")] == ["Calendar"]
