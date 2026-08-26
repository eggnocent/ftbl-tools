from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    Match,
    MatchStatistics,
    TeamCanonical,
    TeamProviderId,
)
from backend.services.source_arbitration_service import (
    prepare_match_source_arbitration,
)
from backend.services.team_stat_snapshot_service import persist_snapshot


SEASON = "2026/2027"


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


def _teams(db) -> tuple[TeamCanonical, TeamCanonical]:
    home = TeamCanonical(canonical_name="Home FC")
    away = TeamCanonical(canonical_name="Away FC")
    db.add_all([home, away])
    db.commit()
    return home, away


def _target(
    home_id: int | None,
    away_id: int | None,
    kickoff: datetime,
    *,
    league: str = "Premier League",
    match_id: int = 90_001,
    stage_key: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=match_id,
        home_team="Home FC",
        away_team="Away FC",
        home_canonical_team_id=home_id,
        away_canonical_team_id=away_id,
        match_date=kickoff,
        league=league,
        season=SEASON,
        stage_key=stage_key,
    )


def _seed_history(
    db,
    *,
    kickoff: datetime,
    league: str,
    count: int,
    home_xg: float = 1.0,
    away_xg: float = 0.5,
) -> None:
    for index in range(count):
        row = Match(
            home_team="Home FC",
            away_team="Away FC",
            match_date=kickoff - timedelta(days=index + 1),
            league=league,
            season=SEASON,
            status="finished",
            home_score=2,
            away_score=1,
        )
        db.add(row)
        db.flush()
        db.add(
            MatchStatistics(
                match_id=row.id,
                home_xg=home_xg,
                away_xg=away_xg,
            )
        )
    db.commit()


def _persist_metric_snapshot(
    db,
    *,
    team: TeamCanonical,
    kickoff: datetime,
    metric_key: str,
    value: float,
    coverage_end_at: datetime | None,
    league: str = "Premier League",
    stage_key: str = "",
) -> None:
    provider_team_id = f"ws-{team.id}"
    mapping = db.query(TeamProviderId).filter_by(
        provider="whoscored",
        provider_team_id=provider_team_id,
    ).first()
    if mapping is None:
        db.add(
            TeamProviderId(
                canonical_team_id=team.id,
                provider="whoscored",
                provider_team_id=provider_team_id,
                provider_team_name=team.canonical_name,
                status="AUTO_VERIFIED",
                source="test",
                created_at=kickoff - timedelta(hours=3),
                updated_at=kickoff - timedelta(hours=3),
            )
        )
        db.commit()
    persist_snapshot(
        db,
        ingestion_run_id=f"{team.id}:{stage_key}:{metric_key}:{value}",
        provider="whoscored",
        source="whoscored_team_statistics",
        canonical_team_id=team.id,
        provider_team_id=provider_team_id,
        provider_team_name=team.canonical_name,
        competition_key=league,
        competition_name=league,
        season_key=SEASON,
        stage_key=stage_key,
        scope="overall",
        available_at=kickoff - timedelta(hours=2),
        coverage_end_at=coverage_end_at,
        scraped_at=kickoff - timedelta(hours=2),
        sample_size=5,
        field_completeness=0.9,
        quality_score=0.9,
        quality_status="VALID",
        metrics={
            metric_key: {
                "value": value,
                "unit": "per_match",
                "sample_size": 5,
                "validation_status": "VALID",
            }
        },
        raw_payload={
            "team": team.id,
            "stage": stage_key,
            "metric": metric_key,
            "value": value,
        },
        adapter_version="test-v1",
        schema_version="canonical-v1",
    )


def test_legacy_mode_does_not_query_or_mutate_stats() -> None:
    class NoQueryDB:
        def query(self, *_args, **_kwargs):
            raise AssertionError("legacy mode must not query the database")

    kickoff = datetime.utcnow() + timedelta(hours=1)
    match = _target(1, 2, kickoff)
    home_stats = {"form": "WWD", "xg_per_match": 1.7}
    away_stats = {"form": "LDL", "xg_per_match": 1.1}
    home_before = dict(home_stats)
    away_before = dict(away_stats)

    context = prepare_match_source_arbitration(
        NoQueryDB(),
        match,
        home_stats,
        away_stats,
        mode="legacy",
    )

    assert home_stats == home_before
    assert away_stats == away_before
    assert context.effective_mode == "legacy"
    assert context.home_candidate_count == 0
    assert context.away_candidate_count == 0
    assert context.resolution is None
    assert context.resolved_home_stats is None
    assert context.resolved_away_stats is None
    assert context.production_selected is False
    assert context.reason_codes == ["LEGACY_MODE"]


def test_explicit_cup_parent_context_overrides_stats_source_inference() -> None:
    class NoQueryDB:
        def query(self, *_args, **_kwargs):
            raise AssertionError("legacy mode must not query the database")

    kickoff = datetime.utcnow() + timedelta(hours=1)
    context = prepare_match_source_arbitration(
        NoQueryDB(),
        _target(1, 2, kickoff, league="Carabao Cup"),
        {"stats_source": "Carabao Cup"},
        {"stats_source": "League One"},
        mode="legacy",
        competition_context={
            "home_parent_competition_key": "League One",
            "away_parent_competition_key": "Championship",
        },
    )

    assert context.home_parent_competition == "League One"
    assert context.away_parent_competition == "Championship"


def test_shadow_domestic_builds_candidate_without_selecting_production(db) -> None:
    home, away = _teams(db)
    kickoff = datetime.utcnow() + timedelta(hours=1)
    _seed_history(
        db,
        kickoff=kickoff,
        league="Premier League",
        count=5,
    )

    context = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="shadow",
        backtest=True,
    )

    assert context.home_candidate_count > 0
    assert context.away_candidate_count > 0
    assert context.resolution is not None
    assert context.candidate_ready is True
    assert context.production_requested is False
    assert context.production_selected is False
    assert context.reason_codes == ["SHADOW_OBSERVATION"]
    assert context.resolution.family_sources["overall_xg"] == "sofascore_pit"


def test_full_domestic_requires_complete_pair_overall_xg_family(db) -> None:
    home, away = _teams(db)
    kickoff = datetime.utcnow() + timedelta(hours=1)
    coverage = kickoff - timedelta(days=1)
    for team, value in ((home, 1.4), (away, 1.1)):
        _persist_metric_snapshot(
            db,
            team=team,
            kickoff=kickoff,
            metric_key="xg_for_pm",
            value=value,
            coverage_end_at=coverage,
        )

    incomplete = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="full",
        backtest=True,
    )

    assert incomplete.resolution is not None
    assert incomplete.resolution.family_sources["overall_xg"] == "whoscored"
    assert incomplete.production_requested is True
    assert incomplete.candidate_ready is False
    assert incomplete.production_selected is False
    assert "CORE_XG_PAIR_NOT_READY" in incomplete.reason_codes
    assert "PRODUCTION_FALLBACK_TO_LEGACY" in incomplete.reason_codes

    for team, value in ((home, 1.0), (away, 1.3)):
        _persist_metric_snapshot(
            db,
            team=team,
            kickoff=kickoff,
            metric_key="xga_pm",
            value=value,
            coverage_end_at=coverage,
        )

    complete = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="full",
        backtest=True,
    )

    assert complete.candidate_ready is True
    assert complete.production_requested is True
    assert complete.production_selected is True
    assert complete.reason_codes == ["ARBITRATED_STATS_ACTIVE"]
    assert complete.resolved_home_stats["xg_per_match"] == 1.4
    assert complete.resolved_home_stats["xga_per_match"] == 1.0
    assert complete.resolved_away_stats["xg_per_match"] == 1.1
    assert complete.resolved_away_stats["xga_per_match"] == 1.3
    assert complete.to_dict()[
        "runtime_legacy_league_average_adjustment_allowed"
    ] is False

    db.query(TeamProviderId).filter(
        TeamProviderId.provider == "whoscored"
    ).update({TeamProviderId.status: "REJECTED"}, synchronize_session=False)
    db.commit()
    revoked = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="full",
        backtest=True,
    )

    assert revoked.home_candidate_count == 0
    assert revoked.away_candidate_count == 0
    assert revoked.production_selected is False
    assert "CORE_XG_PAIR_NOT_READY" in revoked.reason_codes


@pytest.mark.parametrize(
    ("league", "history_league", "stats_source", "expected_scope"),
    [
        ("FA Cup", "Premier League", "Premier League", "domestic_cup"),
        ("FIFA World Cup", "FIFA World Cup", None, "national_team"),
    ],
)
def test_cup_and_national_team_remain_shadow_even_when_candidate_ready(
    db,
    league,
    history_league,
    stats_source,
    expected_scope,
) -> None:
    home, away = _teams(db)
    kickoff = datetime.utcnow() + timedelta(hours=1)
    _seed_history(
        db,
        kickoff=kickoff,
        league=history_league,
        count=2,
    )
    home_stats = {"season": SEASON}
    away_stats = {"season": SEASON}
    if stats_source:
        home_stats["stats_source"] = stats_source
        away_stats["stats_source"] = stats_source

    context = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff, league=league),
        home_stats,
        away_stats,
        mode="full",
        backtest=True,
    )

    assert context.model_scope == expected_scope
    assert context.configured_mode == "full"
    assert context.effective_mode == "shadow"
    assert context.candidate_ready is True
    assert context.production_requested is False
    assert context.production_selected is False
    assert "SPECIAL_COMPETITION_SHADOW_ONLY" in context.reason_codes


def test_pit_candidates_use_only_matches_strictly_before_kickoff(db) -> None:
    home, away = _teams(db)
    kickoff = datetime.utcnow() + timedelta(hours=1)
    _seed_history(
        db,
        kickoff=kickoff,
        league="Premier League",
        count=5,
        home_xg=1.0,
        away_xg=0.5,
    )
    for offset in (timedelta(0), timedelta(minutes=1)):
        row = Match(
            home_team="Home FC",
            away_team="Away FC",
            match_date=kickoff + offset,
            league="Premier League",
            season=SEASON,
            status="finished",
            home_score=9,
            away_score=9,
        )
        db.add(row)
        db.flush()
        db.add(
            MatchStatistics(
                match_id=row.id,
                home_xg=99.0,
                away_xg=99.0,
            )
        )
    db.commit()

    context = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="shadow",
        backtest=True,
    )

    home_xg = context.resolution.home.get_metric("xg_for_pm", "overall")
    away_xg = context.resolution.away.get_metric("xg_for_pm", "overall")
    assert home_xg.value == pytest.approx(1.0)
    assert away_xg.value == pytest.approx(0.5)
    assert home_xg.sample_size == 5
    assert home_xg.provenance["coverage_end_at"] < kickoff.isoformat()


def test_pit_candidates_reject_other_season_and_late_ingestion(db) -> None:
    home, away = _teams(db)
    kickoff = datetime.utcnow() + timedelta(hours=1)
    for season, observed_at in (
        ("2025/2026", kickoff - timedelta(days=1)),
        (SEASON, kickoff + timedelta(minutes=1)),
    ):
        row = Match(
            home_team="Home FC",
            away_team="Away FC",
            match_date=kickoff - timedelta(days=3),
            league="Premier League",
            season=season,
            status="finished",
            home_score=2,
            away_score=1,
            updated_at=observed_at,
        )
        db.add(row)
        db.flush()
        db.add(
            MatchStatistics(
                match_id=row.id,
                home_xg=9.0,
                away_xg=9.0,
                updated_at=observed_at,
            )
        )
    db.commit()

    context = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="shadow",
        backtest=True,
    )

    assert context.candidate_ready is False
    assert context.resolution.family_sources.get("overall_xg") is None


def test_pit_candidates_do_not_clamp_unfinished_coverage_to_kickoff(db) -> None:
    home, away = _teams(db)
    kickoff = datetime.utcnow() + timedelta(hours=4)
    observed_at = kickoff - timedelta(minutes=30)
    row = Match(
        home_team="Home FC",
        away_team="Away FC",
        match_date=kickoff - timedelta(hours=1),
        league="Premier League",
        season=SEASON,
        status="finished",
        home_score=2,
        away_score=1,
        updated_at=observed_at,
    )
    db.add(row)
    db.flush()
    db.add(
        MatchStatistics(
            match_id=row.id,
            home_xg=1.0,
            away_xg=0.5,
            updated_at=observed_at,
        )
    )
    db.commit()

    context = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="shadow",
        backtest=True,
    )

    assert context.candidate_ready is False
    assert any(
        "COVERAGE_REACHES_OR_PASSES_KICKOFF" in item["reasons"]
        for item in context.resolution.home.rejected_candidates
    )


def test_snapshot_with_null_coverage_is_rejected(db) -> None:
    home, away = _teams(db)
    kickoff = datetime.utcnow() + timedelta(hours=1)
    for team, value in ((home, 1.4), (away, 1.1)):
        _persist_metric_snapshot(
            db,
            team=team,
            kickoff=kickoff,
            metric_key="xg_for_pm",
            value=value,
            coverage_end_at=None,
        )
        _persist_metric_snapshot(
            db,
            team=team,
            kickoff=kickoff,
            metric_key="xga_pm",
            value=value,
            coverage_end_at=None,
        )

    context = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="shadow",
        backtest=True,
    )

    # Coverage-less snapshots are excluded by the PIT query itself. They must
    # not enter candidate counts or stage ambiguity bookkeeping.
    assert context.home_candidate_count == 0
    assert context.away_candidate_count == 0
    assert context.candidate_ready is False
    assert context.production_selected is False
    assert not context.resolution.home.metrics
    assert "PAIR_COHERENCE_NO_CANDIDATE_FAMILIES" in (
        context.resolution.home.violations
    )
    assert not context.resolution.home.rejected_candidates


def test_missing_canonical_identity_fails_closed_even_with_pit_history(db) -> None:
    kickoff = datetime.utcnow() + timedelta(hours=1)
    _seed_history(
        db,
        kickoff=kickoff,
        league="Premier League",
        count=5,
    )

    context = prepare_match_source_arbitration(
        db,
        _target(None, None, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="full",
        backtest=True,
    )

    assert context.home_candidate_count > 0
    assert context.away_candidate_count > 0
    assert context.production_requested is True
    assert context.candidate_ready is False
    assert context.production_selected is False
    assert not context.resolution.home.metrics
    reasons = {
        reason
        for rejected in context.resolution.home.rejected_candidates
        for reason in rejected["reasons"]
    }
    assert "CANONICAL_TEAM_ID_MISSING" in reasons
    assert "CANONICAL_TEAM_IDENTITY_NOT_EXACT" in reasons
    assert "PRODUCTION_FALLBACK_TO_LEGACY" in context.reason_codes


def test_ambiguous_stage_scoped_snapshots_fail_closed_until_target_is_known(
    db,
) -> None:
    home, away = _teams(db)
    kickoff = datetime.utcnow() + timedelta(hours=1)
    coverage = kickoff - timedelta(days=1)
    values = {
        "regular": {
            home.id: (1.4, 1.0),
            away.id: (1.1, 1.3),
        },
        "playoff": {
            home.id: (2.4, 2.0),
            away.id: (2.1, 2.3),
        },
    }
    for stage_key, stage_values in values.items():
        for team in (home, away):
            xg, xga = stage_values[team.id]
            _persist_metric_snapshot(
                db,
                team=team,
                kickoff=kickoff,
                metric_key="xg_for_pm",
                value=xg,
                coverage_end_at=coverage,
                stage_key=stage_key,
            )
            _persist_metric_snapshot(
                db,
                team=team,
                kickoff=kickoff,
                metric_key="xga_pm",
                value=xga,
                coverage_end_at=coverage,
                stage_key=stage_key,
            )

    ambiguous = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="full",
        backtest=True,
    )

    assert ambiguous.candidate_ready is False
    assert ambiguous.production_selected is False
    assert ambiguous.home_candidate_count == 0
    assert ambiguous.away_candidate_count == 0
    assert any(
        reason.startswith("AMBIGUOUS_STAGE_CONTEXT:whoscored:whoscored")
        for reason in ambiguous.stage_guard_reasons
    )

    explicit = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff, stage_key="regular"),
        {"season": SEASON},
        {"season": SEASON},
        mode="full",
        backtest=True,
    )

    assert explicit.target_stage_key == "regular"
    assert explicit.candidate_ready is True
    assert explicit.production_selected is True
    assert explicit.home_candidate_count == 2
    assert explicit.away_candidate_count == 2
    assert explicit.resolved_home_stats["xg_per_match"] == pytest.approx(1.4)
    assert explicit.resolved_away_stats["xg_per_match"] == pytest.approx(1.1)


def test_coverage_less_backfill_does_not_poison_stage_ambiguity(db) -> None:
    """Baris backfill legacy tak boleh menjatuhkan snapshot live yang sah.

    Backfill sengaja ditulis `coverage_end_at=NULL` supaya inert terhadap guard
    point-in-time. Tapi dulu ia tetap ikut menentukan AMBIGUITAS stage: stage-nya
    (string kosong) berbenturan dengan stage riil dari dual-write live — persis
    yang terjadi di Brasileirão ('' vs '25039') — sehingga SELURUH kandidat
    WhoScored ke-reject dan resolver kehilangan provider keduanya.
    """
    home, away = _teams(db)
    kickoff = datetime.utcnow() + timedelta(hours=1)
    coverage = kickoff - timedelta(days=1)

    for team, (xg, xga) in ((home, (1.4, 1.0)), (away, (1.1, 1.3))):
        # live dual-write: stage riil + coverage terisi (bisa terpilih)
        for metric_key, value in (("xg_for_pm", xg), ("xga_pm", xga)):
            _persist_metric_snapshot(
                db, team=team, kickoff=kickoff, metric_key=metric_key,
                value=value, coverage_end_at=coverage, stage_key="25039",
            )
        # backfill legacy: stage kosong + TANPA coverage (tak akan pernah lolos PIT)
        for metric_key, value in (("xg_for_pm", xg + 0.5), ("xga_pm", xga + 0.5)):
            _persist_metric_snapshot(
                db, team=team, kickoff=kickoff, metric_key=metric_key,
                value=value, coverage_end_at=None, stage_key="",
            )

    context = prepare_match_source_arbitration(
        db,
        _target(home.id, away.id, kickoff),
        {"season": SEASON},
        {"season": SEASON},
        mode="full",
        backtest=True,
    )

    assert not any(
        reason.startswith("AMBIGUOUS_STAGE_CONTEXT")
        for reason in context.stage_guard_reasons
    )
    assert context.home_candidate_count == 2
    assert context.away_candidate_count == 2
