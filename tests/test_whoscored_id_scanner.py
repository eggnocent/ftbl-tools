"""Tests for WhoScored ID-only scanner."""

from __future__ import annotations

import inspect

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, WhoScoredMatch, WhoScoredStage, WhoScoredTeam
from backend.services import whoscored_id_scanner as scanner_mod
from backend.services.whoscored_id_scanner import (
    LeagueScanSeed,
    MatchCandidate,
    StageCandidate,
    TeamCandidate,
    WhoscoredIdScanner,
    audit_id_scan,
    canonical_season_key,
    extract_stage_id_from_network_payload,
    fixture_count_status_for,
    parse_competition_url,
    parse_match_url,
    parse_stage_url,
    parse_team_url,
)


def make_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return Session()


def test_parse_region_and_tournament_from_seed_url():
    parsed = parse_competition_url("https://www.whoscored.com/Regions/81/Tournaments/3/Germany-Bundesliga")
    assert parsed["region_id"] == 81
    assert parsed["tournament_id"] == 3
    assert parsed["tournament_slug"] == "Germany-Bundesliga"


def test_extract_stage_from_url_and_network_payload():
    url = "https://www.whoscored.com/Regions/81/Tournaments/3/Seasons/10799/Stages/24478/show/germany-bundesliga-2025-2026"
    parsed = parse_stage_url(url)
    assert parsed["season_id"] == "10799"
    assert parsed["stage_id"] == "24478"
    assert extract_stage_id_from_network_payload({"data": {"stageId": 24478}}) == "24478"


def test_extract_team_id_from_team_url():
    parsed = parse_team_url("https://www.whoscored.com/teams/37/show/germany-bayern-munich")
    assert parsed["whoscored_team_id"] == 37
    assert parsed["team_slug"] == "germany-bayern-munich"


def test_extract_match_id_from_match_url():
    parsed = parse_match_url("https://www.whoscored.com/matches/1903412/matchreport/england-premier-league-2025-2026-newcastle-everton")
    assert parsed["whoscored_match_id"] == 1903412


def test_upsert_teams_and_matches_idempotent():
    session = make_session()
    seed = LeagueScanSeed(
        league_key_internal="bundesliga",
        country="Germany",
        competition_name="Bundesliga",
        season="2025-2026",
        seed_url="https://www.whoscored.com/Regions/81/Tournaments/3/Germany-Bundesliga",
        expected_teams=18,
    )
    result = {
        "competition": {"region_id": 81, "tournament_id": 3},
        "stage": StageCandidate(region_id=81, tournament_id=3, season_id="2025-2026", stage_id="24478"),
        "teams": [TeamCandidate(37, "Bayern Munich", "germany-bayern-munich", "https://www.whoscored.com/teams/37/show/germany-bayern-munich")],
        "matches": [MatchCandidate(1, "https://www.whoscored.com/matches/1/matchreport/a-b", home_team_id=37, home_team_name="Bayern Munich")],
        "warnings": [],
        "network_payloads": [],
    }
    scan = WhoscoredIdScanner()
    scan._persist_scan(session, seed, result)
    scan._persist_scan(session, seed, result)
    assert session.query(WhoScoredTeam).count() == 1
    assert session.query(WhoScoredMatch).count() == 1


def test_duplicate_match_id_handled_before_persist():
    matches, duplicate = scanner_mod._dedupe_matches([
        MatchCandidate(10, "https://www.whoscored.com/matches/10/matchreport/a-b"),
        MatchCandidate(10, "https://www.whoscored.com/matches/10/matchreport/a-b"),
        MatchCandidate(11, "https://www.whoscored.com/matches/11/matchreport/c-d"),
    ])
    assert duplicate == 1
    assert [m.whoscored_match_id for m in matches] == [10, 11]


def test_missing_match_id_recorded():
    session = make_session()
    seed = LeagueScanSeed("bundesliga", season="2025-2026", seed_url="https://www.whoscored.com/Regions/81/Tournaments/3/Germany-Bundesliga")
    result = {
        "competition": {"region_id": 81, "tournament_id": 3},
        "stage": StageCandidate(region_id=81, tournament_id=3, season_id="2025-2026", stage_id="24478"),
        "teams": [],
        "matches": [MatchCandidate(None, "https://www.whoscored.com/matches/not-valid", scan_status="MISSING_ID")],
        "warnings": ["missing_match_id"],
        "network_payloads": [],
    }
    WhoscoredIdScanner()._persist_scan(session, seed, result)
    row = session.query(WhoScoredMatch).one()
    assert row.whoscored_match_id is None
    assert row.scan_status == "MISSING_ID"


def test_audit_expected_matches_bundesliga_306():
    session = make_session()
    session.add(WhoScoredStage(
        provider="whoscored",
        league_key_internal="bundesliga",
        season_id="2025-2026",
        stage_id="24478",
        region_id=81,
        tournament_id=3,
    ))
    session.commit()
    audit = audit_id_scan(session, league_key_internal="bundesliga", season="2025-2026")
    assert audit["details"][0]["teams"]["expected"] == 18
    assert audit["details"][0]["matches"]["expected_matches"] == 306
    assert audit["details"][0]["expected_matches_mode"] == "fixed"


def test_canonical_season_key_normalizes_common_labels():
    assert canonical_season_key("2025/2026") == "2025-2026"
    assert canonical_season_key("2025-2026") == "2025-2026"
    assert canonical_season_key("2025") == "2025"


def test_fixture_count_status_fixed_and_dynamic():
    assert fixture_count_status_for(
        expected_matches_mode="fixed",
        expected_matches=306,
        found_matches=306,
        missing_match_ids=0,
        missing_team_id=0,
        missing_kickoff_time=0,
        duplicate_match_ids=0,
    ) == "OK_FULL"
    assert fixture_count_status_for(
        expected_matches_mode="dynamic",
        expected_matches=None,
        found_matches=108,
        missing_match_ids=0,
        missing_team_id=0,
        missing_kickoff_time=0,
        duplicate_match_ids=0,
    ) == "OK_ID_INTEGRITY"
    assert fixture_count_status_for(
        expected_matches_mode="fixed",
        expected_matches=306,
        found_matches=300,
        missing_match_ids=0,
        missing_team_id=0,
        missing_kickoff_time=0,
        duplicate_match_ids=0,
    ) == "WARN_PARTIAL"


def test_audit_active_stages_includes_normalized_fields():
    session = make_session()
    seed = LeagueScanSeed("bundesliga", country="Germany", competition_name="Bundesliga", season="2025/2026", expected_teams=18)
    result = {
        "competition": {"region_id": 81, "tournament_id": 3},
        "stage": StageCandidate(region_id=81, tournament_id=3, season_id="10720", season_label="2025/2026", stage_id="24478"),
        "teams": [TeamCandidate(i, f"Team {i}") for i in range(1, 19)],
        "matches": [
            MatchCandidate(
                i,
                f"https://www.whoscored.com/matches/{i}/show/a-b",
                home_team_id=1,
                away_team_id=2,
                kickoff_time=scanner_mod.datetime(2025, 1, 1, tzinfo=scanner_mod.timezone.utc),
            )
            for i in range(1, 307)
        ],
        "warnings": [],
        "network_payloads": [],
        "duplicate_match_ids": 0,
    }
    WhoscoredIdScanner()._persist_scan(session, seed, result)
    audit = audit_id_scan(session, league_key_internal="bundesliga")
    stage = audit["active_stages"][0]
    assert stage["season_label_raw"] == "2025/2026"
    assert stage["season_key_canonical"] == "2025-2026"
    assert stage["expected_matches_mode"] == "fixed"
    assert stage["fixture_count_status"] == "OK_FULL"
    assert stage["teams_count"] == 18
    assert stage["matches_count"] == 306


def test_scanner_does_not_import_stats_cache_or_sofascore():
    source = inspect.getsource(scanner_mod)
    assert "ws_cache" not in source
    assert "backend.scraper.sofascore" not in source
    assert "from backend.scraper import sofascore" not in source
    assert "whoscored_team_stats" not in source
    assert "whoscored_detailed" not in source
