from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchStatistics
from backend.services.prediction_service import PredictionService
from backend.services.prediction_readiness_service import (
    apply_prediction_readiness_gate,
    build_prediction_readiness,
    build_current_prediction_readiness,
)


def _stats(*, samples=12, age=7, missing=0, scores=12):
    return {
        "matches_played": scores, "xg_per_match": 1.5,
        "xg_home_pm": 1.6, "xg_away_pm": 1.4,
        "avg_goals_for": 1.2, "var_goals_overall": 1.1,
        "_current_xg_matches": samples,
        "_current_score_matches": scores,
        "_current_xg_age_days": age,
        "_current_matches_since_xg": missing,
    }


def _quality(home, away=None):
    return PredictionService._assess_data_quality(
        home, away or _stats(), {}, None, None, "Test League",
    )


def test_old_xg_with_newer_score_only_matches_blocks_betting_not_probability():
    quality = _quality(_stats(samples=11, scores=20, age=58, missing=9))
    assert quality["tier"] == "low"
    assert "XG_HOME_STALE" in quality["xg_gate"]["blocking_reason_codes"]
    model = {
        "poisson_probs": {"lambda_home": 1.8, "lambda_away": 1.5},
        "best_bet": {"market": "btts", "selection": "Yes"},
        "data_quality": quality,
    }
    readiness = build_prediction_readiness(
        audit_snapshot={"graph_audit_result": "PASS"},
        market_odds={"btts": {"yes": 1.9, "no": 1.9}},
        model_result=model, persist_requested=True,
    )
    assert "XG_HOME_STALE" in readiness["blocking_reason_codes"]
    assert readiness["ready_for_probability_model"] is True
    assert readiness["ready_for_market_selection"] is False
    assert readiness["ready_for_value_bet"] is False
    assert "FIX_GRAPH_DATA" in readiness["required_action_codes"]
    apply_prediction_readiness_gate(model, readiness)
    assert model["best_bet"] is None
    assert model["poisson_probs"]["lambda_home"] == 1.8


@pytest.mark.parametrize("samples,age,missing,expected", [
    (12, 7, 0, "high"),
    (6, 7, 0, "medium"),
    (2, 7, 0, "low"),
    (12, 50, 0, "medium"),  # competition break is not missing match evidence
    (12, 30, 3, "high"),  # strict age boundary
    (12, 31, 2, "medium"),
    (12, 31, 3, "low"),
])
def test_xg_quality_uses_actual_sample_and_freshness(samples, age, missing, expected):
    result = _quality(_stats(samples=samples, age=age, missing=missing, scores=max(12, samples+missing)))
    assert result["tier"] == expected
    assert result["xg_evidence"]["home"]["overall_matches"] == samples


def test_venue_sample_is_not_laundered_by_overall_sample():
    home = _stats()
    home.update({"_current_home_xg_matches": 2, "_current_home_score_matches": 6})
    result = _quality(home)
    assert result["tier"] == "low"
    assert "XG_HOME_SAMPLE_TOO_SMALL" in result["xg_gate"]["blocking_reason_codes"]


def test_prior_only_and_external_provider_do_not_inherit_local_freshness_block():
    for extra in (
        {"seasonal_blend": {"metrics": {"xg_home_pm": "prior_only"}}},
        {"stats_source": "arbitrated:fotmob"},
    ):
        home = {**_stats(samples=2, age=58, missing=9), **extra}
        assert not _quality(home)["xg_gate"]["blocking_reason_codes"]


def test_unknown_xg_metadata_is_not_claimed_as_fresh_or_zero():
    home = {key: value for key, value in _stats().items() if not key.startswith("_current")}
    quality = _quality(home)
    assert quality["xg_evidence"]["home"]["overall_matches"] is None
    assert quality["xg_evidence"]["home"]["age_days"] is None
    assert not quality["xg_gate"]["blocking_reason_codes"]


def test_prompt_does_not_reintroduce_rejected_offeff_ratio():
    from backend.core.formatters.team import _format_team_section

    stats = {**_stats(samples=11, scores=19, age=58.66, missing=8),
             "avg_goals_for": 2.2105, "xg_per_match": 1.6127}
    prompt = _format_team_section("Southampton", stats, None, None, "AWAY")
    assert "OffEff:1.37" not in prompt
    assert "2.2105" not in prompt
    assert "OFFEFF_COVERAGE_MISMATCH" in prompt
    assert "do not infer finishing efficiency" in prompt
    assert "58.66" in prompt
    assert "Do not infer current form from stale xG" in prompt
    assert "Last5 :" not in prompt
    assert "Momentum:" not in prompt
    assert "\n  VnL5" not in prompt


def test_prompt_retains_valid_offeff_ratio_with_comparable_samples():
    from backend.core.formatters.team import _format_team_section

    stats = {**_stats(), "avg_goals_for": 1.8, "xg_per_match": 1.5}
    prompt = _format_team_section("Home", stats, None, None, "HOME")
    assert "OffEff:1.2" in prompt
    assert "OFFEFF_COVERAGE_MISMATCH" not in prompt


@pytest.mark.parametrize("newest_stale", [True, False])
def test_live_readiness_keeps_latest_prediction_xg_gate(monkeypatch, newest_stale):
    import backend.services.prediction_readiness_service as readiness_service
    import backend.core.prediction.snapshot_builder as snapshots
    import backend.services.odds_service as odds_service

    monkeypatch.setattr(snapshots, "build_audit_snapshot", lambda *a: {
        "graph_audit_result": "PASS", "details": {"odds": {"status": "AVAILABLE"}},
    })
    monkeypatch.setattr(odds_service, "get_odds_summary", lambda *a: {"btts": {"yes": 1.9, "no": 1.9}})
    monkeypatch.setattr(readiness_service, "_current_competition_context", lambda *a: None)
    monkeypatch.setattr(readiness_service, "_current_domestic_cup_match_state", lambda *a: None)
    monkeypatch.setattr(readiness_service, "_current_uefa_phase_context", lambda *a: (None, None))
    quality = _quality(_stats(samples=11, scores=20, age=58, missing=9))
    healthy = _quality(_stats())
    rows = [
        SimpleNamespace(id=index, prediction_type="btts", prediction_value="Yes",
                        created_at=datetime(2026, 5, 1 + index),
                        feature_snapshot=json.dumps({"data_quality": dq}))
        for index, dq in enumerate([healthy, quality] if newest_stale else [quality, healthy])
    ]
    match = SimpleNamespace(id=100, league="Test League", best_bet=None,
                            best_bet_suppressed=json.dumps({"candidate": {"market": "btts"}}))
    result = build_current_prediction_readiness(None, match, prediction_rows=rows)
    assert ("XG_HOME_STALE" in result["blocking_reason_codes"]) is newest_stale
    assert result["ready_for_market_selection"] is not newest_stale


def test_actual_aggregation_preserves_freshness_through_blend_and_skips_offeff(monkeypatch):
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    cutoff = datetime(2026, 5, 9, 18, 30)
    with sessionmaker(bind=engine)() as db:
        target = Match(id=100, home_team="Home", away_team="Target", league="Test League",
                       season="2025-2026", match_date=cutoff, status="scheduled")
        for index in range(12):
            age = 6 + 5 * index
            db.add(Match(id=index+1, home_team="Home", away_team=f"Away {index}",
                         league=target.league, season=target.season,
                         match_date=cutoff-timedelta(days=age), status="finished",
                         home_score=3, away_score=1, created_at=cutoff-timedelta(days=age)))
            # The most recent xG row is unavailable at cutoff. It must not
            # refresh the age or count; only the six oldest fixtures have xG.
            if index == 0 or index >= 6:
                db.add(MatchStatistics(match_id=index+1, home_xg=1.5, away_xg=1.0,
                                       updated_at=cutoff+timedelta(days=1) if index == 0
                                       else cutoff-timedelta(days=age-1)))
        db.commit()
        service = PredictionService(db)
        monkeypatch.setattr(service, "_prior_season_lambda_baseline", lambda *a, **kw: (None, None, None, {}))
        stats = service._blend_one_early_season_stats(
            {}, target, "Home", None, available_as_of=cutoff,
        )
        assert stats["_current_xg_matches"] == 6
        assert stats["_current_xg_age_days"] == 36
        assert stats["_current_matches_since_xg"] == 6
        quality = _quality(stats)
        assert quality["tier"] == "low"
        assert quality["xg_evidence"]["home"]["coverage_ratio"] == 0.5
        _, _, trace = compute_legacy_lambda(stats, _stats(), "Test League")
        assert "OFFEFF_COVERAGE_MISMATCH" in trace["warnings"]
        assert not any(step["name"] == "off_eff_home" for step in trace["steps"])
    engine.dispose()
