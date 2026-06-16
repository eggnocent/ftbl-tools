"""Tests for WhoScored international ID-only scanner mode."""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, WhoScoredMatch, WhoScoredTeam, WhoScoredTeamStatsCanonical, WhoScoredTeamStatsRaw
from backend.services.whoscored_id_scanner import (
    LeagueScanSeed,
    MatchCandidate,
    ScanPayload,
    StageCandidate,
    TeamCandidate,
    WhoscoredInternationalIdScanner,
    audit_id_scan,
    fixture_count_status_for,
    generate_team_aliases,
    normalize_international_seed,
    _discover_stages,
)
from backend.tools import (
    whoscored_international_id_scan,
    whoscored_international_id_scan_batch,
    whoscored_international_multistage_scan_batch,
)


def make_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return Session()


def test_international_scanner_does_not_require_fixed_match_count():
    seed = normalize_international_seed(LeagueScanSeed(
        league_key_internal="uefa.euro",
        competition_name="EURO",
        season="2024",
        seed_url="https://www.whoscored.com/Regions/247/Tournaments/124/International-European-Championship",
        competition_type="international",
    ))

    assert seed.expected_matches is None
    assert seed.expected_matches_mode == "dynamic"
    assert seed.season_completeness == "UNKNOWN_OR_DYNAMIC"


def test_qualifier_scanner_accepts_dynamic_match_count():
    assert fixture_count_status_for(
        expected_matches_mode="dynamic",
        expected_matches=None,
        found_matches=42,
        missing_match_ids=0,
        missing_team_id=0,
        missing_kickoff_time=0,
        duplicate_match_ids=0,
    ) == "OK_ID_INTEGRITY"


def test_national_team_alias_generation_works():
    assert "USA" in generate_team_aliases("United States")
    assert "Czech Republic" in generate_team_aliases("Czechia")


def test_missing_seed_url_becomes_seed_url_not_confirmed():
    item = {
        "competition_key_internal": "fifa.friendlies",
        "competition_name": "FIFA Friendlies",
        "season": "2025-2026",
        "enabled": False,
        "seed_url": None,
        "disabled_reason": "SEED_URL_NOT_CONFIRMED",
    }

    result = whoscored_international_id_scan_batch._disabled_result(item)

    assert result["status"] == "SEED_URL_NOT_CONFIRMED"
    assert result["skipped"] is True


def test_pending_world_cup_stage_becomes_pending_not_available():
    config = json.loads(Path("config/whoscored_international_competitions.json").read_text())
    world_cup = next(item for item in config if item["competition_key_internal"] == "fifa.world_cup")

    assert world_cup["disabled_reason"] == "PENDING_NOT_AVAILABLE_ON_WHOSCORED"
    assert world_cup["enabled"] is False


def test_unsupported_club_cups_are_not_in_world_cup_task_config():
    config = json.loads(Path("config/whoscored_international_competitions.json").read_text())
    keys = {item["competition_key_internal"] for item in config}

    assert "conmebol.libertadores" not in keys
    assert "eng.fa" not in keys
    assert "eng.league_cup" not in keys


def test_international_persist_marks_national_teams_and_dynamic_status():
    session = make_session()
    seed = LeagueScanSeed(
        league_key_internal="uefa.wc_qualifiers",
        competition_name="UEFA WC Qualifiers",
        season="2026",
        seed_url="https://www.whoscored.com/Regions/247/Tournaments/1/International",
        competition_type="qualifier",
        is_national_team=True,
    )
    result = {
        "competition": {"region_id": 247, "tournament_id": 1},
        "stage": StageCandidate(region_id=247, tournament_id=1, season_id="2026", stage_id="9001"),
        "teams": [
            TeamCandidate(345, "England", "england-england", "https://www.whoscored.com/teams/345/show/england-england"),
            TeamCandidate(340, "Portugal", "portugal-portugal", "https://www.whoscored.com/teams/340/show/portugal-portugal"),
        ],
        "matches": [
            MatchCandidate(
                123,
                "https://www.whoscored.com/matches/123/show/international-england-portugal",
                home_team_id=345,
                away_team_id=340,
                home_team_name="England",
                away_team_name="Portugal",
                kickoff_time=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
            )
        ],
        "warnings": [],
        "network_payloads": [],
        "duplicate_match_ids": 0,
    }

    WhoscoredInternationalIdScanner()._persist_scan(session, normalize_international_seed(seed), result)
    audit = audit_id_scan(session, league_key_internal="uefa.wc_qualifiers")
    team = session.query(WhoScoredTeam).filter_by(team_name="England").one()
    match = session.query(WhoScoredMatch).one()

    assert audit["details"][0]["expected_matches_mode"] == "dynamic"
    assert audit["details"][0]["fixture_count_status"] == "OK_ID_INTEGRITY"
    assert team.is_national_team is True
    assert team.country_name == "England"
    assert match.tournament_id == 1


def test_no_stats_scraping_performed_by_international_batch_tool():
    source = inspect.getsource(whoscored_international_id_scan_batch)

    assert "whoscored_team_stats" not in source
    assert "WhoScoredTeamStatsRaw" not in source
    assert "WhoScoredTeamStatsCanonical" not in source
    assert make_session().query(WhoScoredTeamStatsRaw).count() == 0
    assert make_session().query(WhoScoredTeamStatsCanonical).count() == 0


def test_international_single_scan_tool_uses_international_scanner():
    source = inspect.getsource(whoscored_international_id_scan)

    assert "WhoscoredInternationalIdScanner" in source
    assert "--competition-key" in source
    assert 'expected_matches_mode="dynamic"' in source
    assert 'is_national_team=True' in source


def test_multistage_discovery_collects_stage_urls_for_same_tournament_season():
    seed = LeagueScanSeed(
        league_key_internal="uefa.wc_qualifiers",
        competition_name="UEFA WC Qualifiers",
        season="2026",
        seed_url="https://www.whoscored.com/regions/247/tournaments/721/seasons/10555/stages/24262/show/international-world-cup-qualification-uefa-2025-2026",
        competition_type="qualifier",
    )
    snapshots = [{
        "source": "seed_page",
        "links": [
            {
                "href": "https://www.whoscored.com/regions/247/tournaments/721/seasons/10555/stages/24262/show/international-world-cup-qualification-uefa-2025-2026",
                "text": "Group A",
            },
            {
                "href": "https://www.whoscored.com/regions/247/tournaments/721/seasons/10555/stages/24263/show/international-world-cup-qualification-uefa-2025-2026",
                "text": "Group B",
            },
            {
                "href": "https://www.whoscored.com/regions/247/tournaments/999/seasons/10555/stages/99999/show/other",
                "text": "Other tournament",
            },
        ],
        "selects": [],
        "html": "",
    }]

    stages = _discover_stages(seed, snapshots, [])

    assert [stage.stage_id for stage in stages] == ["24262", "24263"]
    assert all(stage.tournament_id == 721 for stage in stages)


def test_multistage_status_distinguishes_stage_only_and_multi_stage():
    assert whoscored_international_multistage_scan_batch._coverage_status(
        [{"matches_count": 12}],
        discovered_count=1,
    ) == "OK_STAGE_ONLY"
    assert whoscored_international_multistage_scan_batch._coverage_status(
        [{"matches_count": 12}, {"matches_count": 10}],
        discovered_count=2,
    ) == "OK_MULTI_STAGE"
    assert whoscored_international_multistage_scan_batch._coverage_status(
        [{"matches_count": 12}, {"matches_count": 0}],
        discovered_count=2,
    ) == "WARN_PARTIAL_TOURNAMENT"
    assert whoscored_international_multistage_scan_batch._coverage_status(
        [
            {"matches_count": 12, "scan_status": "OK"},
            {"matches_count": 0, "scan_status": "DISCOVERED_COMPOSITE_STAGE"},
        ],
        discovered_count=2,
    ) == "OK_STAGE_ONLY"


def test_multistage_batch_tool_does_not_import_stats_scrapers():
    source = inspect.getsource(whoscored_international_multistage_scan_batch)

    assert "whoscored_team_stats" not in source
    assert "WhoScoredTeamStatsRaw" not in source
    assert "WhoScoredTeamStatsCanonical" not in source
