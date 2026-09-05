from __future__ import annotations

from dataclasses import replace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, WhoScoredCompetition, WhoScoredStage
from backend.services.tier_a_whoscored_service import (
    DiscoveredWhoScoredStage,
    TIER_A_WHOSCORED_LOCATORS,
    TierAWhoScoredError,
    resolve_stage,
)


class FakeDiscovery:
    def __init__(self, stages: list[DiscoveredWhoScoredStage]) -> None:
        self.stages = stages
        self.calls: list[tuple[str, str]] = []

    def discover(self, *, league, locator, target_season):
        self.calls.append((league.league_key, target_season))
        return self.stages


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _stage(**overrides) -> DiscoveredWhoScoredStage:
    stage = DiscoveredWhoScoredStage(
        region_id=252,
        tournament_id=2,
        season_id="11111",
        stage_id="25555",
        provider_season="2026-2027",
        stage_name="Premier League",
        stage_slug="premier-league-2026-2027",
        url=(
            "https://www.whoscored.com/regions/252/tournaments/2/"
            "seasons/11111/stages/25555/show/premier-league-2026-2027"
        ),
        discovery_source="page_url",
    )
    return replace(stage, **overrides)


def _cache_stage(db, *, season="2026-2027", status="OK") -> None:
    db.add(WhoScoredCompetition(
        provider="whoscored",
        league_key_internal="eng.1",
        region_id=252,
        tournament_id=2,
        season_id="11111",
        season_label=season,
        season_key_canonical=season,
        discovery_source="page_url",
        scan_status=status,
        status=status,
    ))
    db.add(WhoScoredStage(
        provider="whoscored",
        league_key_internal="eng.1",
        region_id=252,
        tournament_id=2,
        season_id="11111",
        stage_id="25555",
        stage_name="Premier League",
        stage_slug=f"premier-league-{season}",
        raw_url=(
            "https://www.whoscored.com/regions/252/tournaments/2/"
            f"seasons/11111/stages/25555/show/premier-league-{season}"
        ),
        discovery_source="page_url",
        scan_status=status,
        status=status,
    ))
    db.commit()


def test_locator_registry_has_only_stable_coordinates_for_every_tier_a_league() -> None:
    assert len(TIER_A_WHOSCORED_LOCATORS) == 17
    assert TIER_A_WHOSCORED_LOCATORS["eng.1"].region_id == 252
    assert TIER_A_WHOSCORED_LOCATORS["eng.1"].tournament_id == 2
    for locator in TIER_A_WHOSCORED_LOCATORS.values():
        assert not hasattr(locator, "season_id")
        assert not hasattr(locator, "stage_id")


def test_resolver_uses_exact_target_cache_without_discovery(db) -> None:
    _cache_stage(db)
    discovery = FakeDiscovery([])

    resolved = resolve_stage(db, "eng.1", "2026-2027", discovery=discovery)

    assert resolved.stage_id == 25555
    assert resolved.season_id == 11111
    assert resolved.target_season == "2026-2027"
    assert resolved.provider_season == "2026-2027"
    assert resolved.discovery_source == "cache"
    assert discovery.calls == []


def test_resolver_discovers_and_caches_exact_rollover_season(db) -> None:
    discovery = FakeDiscovery([_stage()])

    resolved = resolve_stage(db, "eng.1", "2026-2027", discovery=discovery)

    assert resolved.stage_id == 25555
    assert resolved.discovery_source == "page_url"
    assert discovery.calls == [("eng.1", "2026-2027")]
    competition = db.query(WhoScoredCompetition).one()
    cached_stage = db.query(WhoScoredStage).one()
    assert competition.season_key_canonical == "2026-2027"
    assert competition.league_key_internal == "eng.1"
    assert cached_stage.stage_id == "25555"


def test_resolver_rediscoveries_when_cached_stage_is_stale(db) -> None:
    _cache_stage(db, status="STALE")
    discovery = FakeDiscovery([_stage(stage_id="26666")])

    resolved = resolve_stage(db, "eng.1", "2026-2027", discovery=discovery)

    assert resolved.stage_id == 26666
    assert discovery.calls == [("eng.1", "2026-2027")]


def test_resolver_rejects_previous_provider_season_without_fallback(db) -> None:
    discovery = FakeDiscovery([_stage(provider_season="2025-2026")])

    with pytest.raises(TierAWhoScoredError) as exc_info:
        resolve_stage(db, "eng.1", "2026-2027", discovery=discovery)

    assert exc_info.value.code == "TARGET_SEASON_UNAVAILABLE"
    assert exc_info.value.status_code == 409
    assert exc_info.value.context["target_season"] == "2026-2027"
    assert exc_info.value.context["provider_seasons"] == ["2025-2026"]


def test_resolver_selects_regular_stage_and_excludes_playoff(db) -> None:
    discovery = FakeDiscovery([
        _stage(stage_id="25555", stage_name="Regular Season"),
        _stage(stage_id="25556", stage_name="Promotion Play-off"),
        _stage(stage_id="25557", stage_name="Relegation Round"),
        _stage(stage_id="25558", stage_name="Championship Group"),
        _stage(stage_id="25559", stage_name="Championship-Round"),
    ])

    resolved = resolve_stage(db, "eng.1", "2026-2027", discovery=discovery)

    assert resolved.stage_id == 25555


def test_resolver_accepts_championship_competition_as_regular_stage(db) -> None:
    discovery = FakeDiscovery([
        _stage(tournament_id=7, stage_name="Championship", stage_slug="england-championship-2026-2027"),
        _stage(tournament_id=7, stage_id="25556", stage_name="Championship Play-offs", stage_slug="england-championship-play-offs-2026-2027"),
    ])

    resolved = resolve_stage(db, "eng.2", "2026-2027", discovery=discovery)

    assert resolved.stage_id == 25555
    assert resolved.provider_season == "2026-2027"


def test_resolver_fails_when_regular_stage_is_ambiguous(db) -> None:
    discovery = FakeDiscovery([
        _stage(stage_id="25555", stage_name="Regular Season"),
        _stage(stage_id="25556", stage_name="First Phase"),
    ])

    with pytest.raises(TierAWhoScoredError) as exc_info:
        resolve_stage(db, "eng.1", "2026-2027", discovery=discovery)

    assert exc_info.value.code == "AMBIGUOUS_REGULAR_STAGE"
    assert exc_info.value.status_code == 409
    assert exc_info.value.context["candidate_stage_ids"] == ["25555", "25556"]


def test_force_discovery_bypasses_valid_cache_for_one_retry(db) -> None:
    _cache_stage(db)
    discovery = FakeDiscovery([_stage(stage_id="26666", season_id="12222")])

    resolved = resolve_stage(
        db,
        "eng.1",
        "2026-2027",
        discovery=discovery,
        force_discovery=True,
    )

    assert resolved.stage_id == 26666
    assert resolved.season_id == 12222
    assert discovery.calls == [("eng.1", "2026-2027")]
