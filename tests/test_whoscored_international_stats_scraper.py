"""Unit tests for WhoScored international stats ingestion helpers."""

from __future__ import annotations

import inspect

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    WhoScoredCompetition,
    WhoScoredStage,
    WhoScoredTeamStatsCanonical,
    WhoScoredTeamStatsRaw,
)
from backend.services.whoscored_mapping_service import (
    WhoScoredCollectSpec,
    _canonical_detailed_metrics,
    _float_or_none,
    _stats_page_url,
)
from backend.tools import whoscored_stats_scrape_batch


def make_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return Session()


def test_stats_batch_requires_international_only_and_avoids_production_paths():
    source = inspect.getsource(whoscored_stats_scrape_batch)

    assert "--international-only" in source
    assert "from backend.models.database import TeamStats" not in source
    assert "Prediction" not in source
    assert "openai" not in source.lower()


def test_build_collect_spec_sets_national_team_metadata():
    session = make_session()
    comp = WhoScoredCompetition(
        provider="whoscored",
        league_key_internal="uefa.wc_qualifiers",
        season_id="10555",
        country="International",
        region_id=247,
        region_name="International",
        tournament_id=721,
        tournament_name="UEFA WC Qualifiers",
        season_key_canonical="2025-2026",
        competition_type="qualifier",
    )
    stages = [
        WhoScoredStage(
            provider="whoscored",
            league_key_internal="uefa.wc_qualifiers",
            season_id="10555",
            stage_id="24263",
            stage_name="Group A",
            region_id=247,
            tournament_id=721,
            competition_type="qualifier",
            status="OK",
            scan_status="OK",
        ),
        WhoScoredStage(
            provider="whoscored",
            league_key_internal="uefa.wc_qualifiers",
            season_id="10555",
            stage_id="24264",
            stage_name="Group B",
            region_id=247,
            tournament_id=721,
            competition_type="qualifier",
            status="OK",
            scan_status="OK",
        ),
    ]
    session.add(comp)
    session.add_all(stages)
    session.commit()

    spec = whoscored_stats_scrape_batch.build_collect_spec(session, stages[0], comp)

    assert spec.is_national_team is True
    assert spec.competition_type == "qualifier"
    assert spec.confederation == "UEFA"
    assert spec.stage_status == "OK_MULTI_STAGE"
    assert spec.stage_coverage_type == "multi_stage"
    assert spec.tournament_coverage_status == "partial_or_dynamic"
    assert spec.include_detailed is True


def test_show_stage_url_is_converted_to_teamstatistics_route():
    spec = WhoScoredCollectSpec(
        league_key_internal="uefa.wc_qualifiers",
        season_id="10555",
        stage_id="24949",
        region_id=247,
        tournament_id=721,
        stats_url=(
            "https://www.whoscored.com/regions/247/tournaments/721/seasons/10555/"
            "stages/24949/show/international-world-cup-qualification-uefa-2025-2026#popular"
        ),
    )

    assert _stats_page_url(spec).endswith(
        "/stages/24949/teamstatistics/international-world-cup-qualification-uefa-2025-2026"
    )


def test_canonical_detailed_metrics_keep_missing_values_null():
    session = make_session()
    spec = WhoScoredCollectSpec(
        league_key_internal="fifa.friendlies",
        season_id="10965",
        stage_id="25375",
        competition_type="international",
        is_national_team=True,
    )
    rows = [
        ("key-passes", "default", "keyPassesTotal", 8.0),
        ("shots", "zones", "shotPenaltyArea", 6.0),
        ("shots", "zones", "shotsTotal", 12.0),
        ("passes", "default", "passLongBallAccurate", 10.0),
        ("passes", "default", "passLongBallInaccurate", 5.0),
        ("passes", "default", "passTotal", 100.0),
        ("passes", "default", "shortPassAccurate", 70.0),
        ("passes", "default", "shortPassInaccurate", 10.0),
        ("dribbles", "default", "dribbleWon", 3.0),
        ("dribbles", "default", "dribbleTotal", 6.0),
        ("aerial", "default", "duelAerialWon", 4.0),
        ("aerial", "default", "duelAerialTotal", 8.0),
        ("passes", "default", "ignoredNA", None),
    ]
    for category, subcategory, raw_field, value in rows:
        session.add(WhoScoredTeamStatsRaw(
            provider="whoscored",
            cache_key=f"k:{category}:{raw_field}",
            league_key_internal="fifa.friendlies",
            competition_key_internal="fifa.friendlies",
            competition_type="international",
            season_id="10965",
            stage_id="25375",
            scope="overall",
            category_key=category,
            subcategory_key=subcategory,
            rate_mode="per_game",
            team_id=999,
            team_name="Exampleland",
            is_national_team=True,
            raw_field_name=raw_field,
            raw_value=value,
            metric_type="count",
            raw_payload='{"native":"per_game"}',
        ))
    session.commit()

    metrics = _canonical_detailed_metrics(session, spec, team_id=999, scope="Overall")

    assert metrics["key_passes_pm"] == 8.0
    assert metrics["box_shot_rate"] == 0.5
    assert metrics["long_ball_share"] == 0.15
    assert metrics["short_pass_accuracy"] == 0.875
    assert metrics["dribble_success_rate"] == 0.5
    assert metrics["aerial_win_rate"] == 0.5
    assert _float_or_none("N/A") is None


def test_stage_audit_marks_missing_home_away_as_partial_not_exception():
    session = make_session()
    spec = WhoScoredCollectSpec(
        league_key_internal="caf.wc_qualifiers",
        season_id="9794",
        stage_id="22111",
        tournament_name="CAF WC Qualifiers",
        competition_type="qualifier",
        is_national_team=True,
    )
    session.add(WhoScoredTeamStatsRaw(
        provider="whoscored",
        cache_key="basic",
        league_key_internal="caf.wc_qualifiers",
        competition_key_internal="caf.wc_qualifiers",
        competition_type="qualifier",
        season_id="9794",
        stage_id="22111",
        scope="overall",
        category_key="summary",
        subcategory_key="all",
        rate_mode="per_game",
        team_id=1,
        team_name="Example",
        is_national_team=True,
        raw_field_name="rating",
        raw_value=6.8,
        raw_payload='{"native":"per_game"}',
    ))
    session.add(WhoScoredTeamStatsCanonical(
        provider="whoscored",
        cache_key="canonical",
        league_key_internal="caf.wc_qualifiers",
        competition_key_internal="caf.wc_qualifiers",
        competition_type="qualifier",
        season_id="9794",
        stage_id="22111",
        scope="overall",
        team_id=1,
        team_name="Example",
        is_national_team=True,
        valid_apps_per_metric='{"rating": 1}',
        field_completeness=0.1,
        provider_confidence=0.1,
    ))
    session.commit()

    audit = whoscored_stats_scrape_batch.stage_audit(session, spec, {"ok": True})

    assert audit.summary == "OK"
    assert audit.status == "WARN_PARTIAL"
    assert "missing_or_unavailable" in (audit.notes or "")
