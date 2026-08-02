from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.eval.source_arbitration_eval import normalize_probabilities
from backend.core.math.ensemble import _compute_ensemble_markets
from backend.models.database import (
    Base,
    Match,
    MatchStatistics,
    SourceArbitrationEvalSnapshot,
    TeamCanonical,
)
from backend.services.source_arbitration_eval_service import (
    EVALUATION_ENGINE_VERSION,
    freeze_source_arbitration_evaluation,
)
from backend.services.prediction_service import PredictionService
from backend.services.source_arbitration_service import (
    prepare_match_source_arbitration,
)


class _PredictionServiceStub:
    def _compute_adjusted_lambdas(self, home, away, _league):
        raise AssertionError(
            "source-only evaluation must not read legacy league references"
        )


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _forward_context(db):
    home_team = TeamCanonical(canonical_name="Home FC")
    away_team = TeamCanonical(canonical_name="Away FC")
    db.add_all([home_team, away_team])
    db.commit()
    kickoff = datetime.utcnow() + timedelta(hours=2)
    for index in range(5):
        match = Match(
            home_team="Home FC",
            away_team="Away FC",
            match_date=kickoff - timedelta(days=index + 1),
            league="Premier League",
            season="2026/2027",
            status="finished",
            home_score=2,
            away_score=1,
        )
        db.add(match)
        db.flush()
        db.add(
            MatchStatistics(
                match_id=match.id,
                home_xg=1.4,
                away_xg=0.8,
            )
        )
    db.commit()
    target = Match(
        home_team="Home FC",
        away_team="Away FC",
        home_canonical_team_id=home_team.id,
        away_canonical_team_id=away_team.id,
        match_date=kickoff,
        league="Premier League",
        season="2026/2027",
        status="scheduled",
    )
    db.add(target)
    db.commit()
    home_stats = {
        "league": "Premier League",
        "season": "2026/2027",
        "matches_played": 5,
        "xg_per_match": 1.5,
        "xga_per_match": 1.0,
        "adj_lambda": 1.5,
    }
    away_stats = {
        "league": "Premier League",
        "season": "2026/2027",
        "matches_played": 5,
        "xg_per_match": 1.0,
        "xga_per_match": 1.4,
        "adj_lambda": 1.0,
    }
    context = prepare_match_source_arbitration(
        db,
        target,
        home_stats,
        away_stats,
        mode="shadow",
    )
    return target, home_stats, away_stats, context


def test_runtime_freeze_writes_complete_idempotent_five_mode_group(db) -> None:
    match, home_stats, away_stats, context = _forward_context(db)
    actual = _compute_ensemble_markets(
        1.5,
        1.0,
        n_matches=5,
        match_league=match.league,
    )
    result = {"poisson_probs": actual}

    first = freeze_source_arbitration_evaluation(
        db,
        prediction_service=_PredictionServiceStub(),
        context=context,
        match=match,
        final_home_stats=home_stats,
        final_away_stats=away_stats,
        result=result,
        persist=True,
        backtest=False,
    )
    second = freeze_source_arbitration_evaluation(
        db,
        prediction_service=_PredictionServiceStub(),
        context=context,
        match=match,
        final_home_stats=home_stats,
        final_away_stats=away_stats,
        result=result,
        persist=True,
        backtest=False,
    )

    assert first["status"] == "FROZEN"
    assert first["rows"] == 5
    assert first["family_sources"]
    assert second["evaluation_group_id"] == first["evaluation_group_id"]
    rows = db.query(SourceArbitrationEvalSnapshot).all()
    assert len(rows) == 5
    by_mode = {row.mode: row for row in rows}
    assert by_mode["legacy_current"].excluded_from_metrics is False
    assert by_mode["resolved_hybrid"].excluded_from_metrics is False
    assert by_mode["whoscored_only"].exclusion_reason == "MODE_SOURCE_UNAVAILABLE"
    assert by_mode["naive_both"].exclusion_reason == "MODE_SOURCE_UNAVAILABLE"
    assert by_mode["legacy_current"].source_provenance_json["uses_llm"] is False
    assert (
        by_mode["legacy_current"].source_provenance_json["evaluation_engine"]
        == EVALUATION_ENGINE_VERSION
    )
    assert by_mode["legacy_current"].source_provenance_json[
        "league_reference_adjustment"
    ] == "disabled_pending_same_provider_pit_reference"


def test_runtime_freeze_skips_no_persist(db) -> None:
    match, home_stats, away_stats, context = _forward_context(db)
    output = freeze_source_arbitration_evaluation(
        db,
        prediction_service=_PredictionServiceStub(),
        context=context,
        match=match,
        final_home_stats=home_stats,
        final_away_stats=away_stats,
        result={},
        persist=False,
        backtest=False,
    )
    assert output["status"] == "SKIPPED_NO_PERSIST"
    assert db.query(SourceArbitrationEvalSnapshot).count() == 0


def test_runtime_freeze_keeps_distinct_pre_kickoff_decisions(db) -> None:
    match, home_stats, away_stats, context = _forward_context(db)
    result = {
        "poisson_probs": _compute_ensemble_markets(
            1.5,
            1.0,
            n_matches=5,
            match_league=match.league,
        )
    }
    first = freeze_source_arbitration_evaluation(
        db,
        prediction_service=_PredictionServiceStub(),
        context=context,
        match=match,
        final_home_stats=home_stats,
        final_away_stats=away_stats,
        result=result,
        persist=True,
        backtest=False,
    )
    later_context = replace(
        context,
        decision_at=context.decision_at + timedelta(minutes=1),
    )
    second = freeze_source_arbitration_evaluation(
        db,
        prediction_service=_PredictionServiceStub(),
        context=later_context,
        match=match,
        final_home_stats=home_stats,
        final_away_stats=away_stats,
        result=result,
        persist=True,
        backtest=False,
    )

    assert second["evaluation_group_id"] != first["evaluation_group_id"]
    assert db.query(SourceArbitrationEvalSnapshot).count() == 10


def test_eval_probability_normalizer_accepts_ensemble_percent_shape() -> None:
    normalized = normalize_probabilities(
        {
            "p1x2": {"home": 50.0, "draw": 30.0, "away": 20.0},
            "ou_table": {"2.5": 42.0},
            "p_btts": {"yes": 55.0, "no": 45.0},
        }
    )
    assert normalized == {
        "home_win": pytest.approx(0.5),
        "draw": pytest.approx(0.3),
        "away_win": pytest.approx(0.2),
        "under_2_5": pytest.approx(0.58),
        "btts_yes": pytest.approx(0.55),
    }


def test_production_arbitration_skips_mutable_legacy_league_reference() -> None:
    service = PredictionService.__new__(PredictionService)
    calls = []

    def legacy_adjustment(*_args):
        calls.append(True)
        return 9.0, 9.0

    service._compute_adjusted_lambdas = legacy_adjustment
    stats = {"xg_per_match": 1.2, "xga_per_match": 1.0}

    selected = service._compute_adjusted_lambdas_for_source_context(
        stats,
        stats,
        "Premier League",
        SimpleNamespace(production_selected=True),
    )
    shadow = service._compute_adjusted_lambdas_for_source_context(
        stats,
        stats,
        "Premier League",
        SimpleNamespace(production_selected=False),
    )

    assert selected == (None, None)
    assert shadow == (9.0, 9.0)
    assert calls == [True]
