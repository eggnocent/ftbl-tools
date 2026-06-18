from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    FifaRankingSnapshot,
    FifaTeamRanking,
    FotMobManagerProfile,
    FotMobMatchLineupPlayer,
    FotMobMatchPlayerStats,
    Match,
    MatchManagerAssignment,
    MatchOdds,
    MatchPreviousMeeting,
    MatchProviderId,
    MatchRecentForm,
    MatchVenueContext,
)
from backend.services.team_identity_service import TeamIdentityService
from backend.tools.audit_match_graph_integrity import build_audit


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        yield db
    finally:
        db.close()


def seed_graph(
    session,
    *,
    fotmob_match=True,
    whoscored_url=True,
    manager_profiles=True,
    stats_join=True,
    previous_meetings=True,
    odds=True,
):
    identity = TeamIdentityService(session)
    home = identity.upsert_canonical_team("England", country="England", is_national_team=True)
    away = identity.upsert_canonical_team("Croatia", country="Croatia", is_national_team=True)
    for team, prefix in ((home, "h"), (away, "a")):
        identity.upsert_provider_mapping(team.id, "espn", f"{prefix}e", team.canonical_name, status="AUTO_VERIFIED")
        identity.upsert_provider_mapping(team.id, "fotmob", f"{prefix}f", team.canonical_name, status="AUTO_VERIFIED")
        identity.upsert_provider_mapping(team.id, "whoscored", f"{prefix}w", team.canonical_name, status="AUTO_VERIFIED")
    match = Match(
        id=15787,
        home_team="England",
        away_team="Croatia",
        match_date=datetime(2026, 6, 18, 3, 0, 0),
        league="FIFA World Cup",
        home_canonical_team_id=home.id,
        away_canonical_team_id=away.id,
        whoscored_url="https://www.whoscored.com/matches/1953900/show/x" if whoscored_url else None,
    )
    session.add(match)
    session.flush()
    session.add(MatchProviderId(
        match_id=str(match.id),
        provider="whoscored",
        provider_match_id="1953900",
        provider_match_url=match.whoscored_url if whoscored_url else None,
        status="AUTO_VERIFIED",
        source="test",
    ))
    if fotmob_match:
        session.add(MatchProviderId(
            match_id=str(match.id),
            provider="fotmob",
            provider_match_id="4667825",
            provider_match_url="https://www.fotmob.com/matches/x#4667825",
            status="AUTO_VERIFIED",
            source="test",
        ))
    if previous_meetings:
        for idx in range(1, 7):
            session.add(MatchPreviousMeeting(
                match_id=str(match.id),
                source="whoscored_dom",
                meeting_order=idx,
                home_team_name="England",
                away_team_name="Croatia",
                home_score=1,
                away_score=0,
            ))
    for side, team in (("home", home), ("away", away)):
        for idx in range(1, 6):
            session.add(MatchRecentForm(
                match_id=str(match.id),
                canonical_team_id=team.id,
                source="whoscored_dom",
                context_side=side,
                form_order=idx,
                opponent_name=f"Opponent {idx}",
                result="W",
            ))
    session.add(MatchVenueContext(
        match_id=str(match.id),
        source="whoscored_dom",
        venue_name="Wembley Stadium",
        raw_json={"_validation": {"status": "MATCHED"}},
    ))
    players = [
        ("p1", home.id, "hf", "home", "starter"),
        ("p2", away.id, "af", "away", "starter"),
    ]
    for player_id, team_id, fotmob_team_id, side, role in players:
        session.add(FotMobMatchLineupPlayer(
            match_id=str(match.id),
            fotmob_match_id="4667825",
            canonical_team_id=team_id,
            fotmob_team_id=fotmob_team_id,
            fotmob_player_id=player_id,
            player_name=f"Player {player_id}",
            side=side,
            lineup_role=role,
        ))
        session.add(FotMobMatchPlayerStats(
            match_id=str(match.id),
            fotmob_match_id="4667825",
            canonical_team_id=team_id,
            fotmob_team_id=fotmob_team_id,
            fotmob_player_id=player_id,
            player_name=f"Player {player_id}",
            side=side,
            minutes_played=90,
            rating=Decimal("7.1"),
        ))
    if not stats_join:
        session.add(FotMobMatchPlayerStats(
            match_id=str(match.id),
            fotmob_match_id="4667825",
            canonical_team_id=home.id,
            fotmob_team_id="hf",
            fotmob_player_id="missing-lineup",
            player_name="Missing Lineup",
            side="home",
            minutes_played=1,
            rating=Decimal("6.0"),
        ))
    for side, team, manager_id, manager_name in (
        ("home", home, "m1", "Home Manager"),
        ("away", away, "m2", "Away Manager"),
    ):
        session.add(MatchManagerAssignment(
            match_id=str(match.id),
            canonical_team_id=team.id,
            fotmob_team_id=f"{side[0]}f",
            side=side,
            fotmob_manager_id=manager_id,
            manager_name=manager_name,
        ))
        if manager_profiles:
            session.add(FotMobManagerProfile(
                fotmob_manager_id=manager_id,
                manager_name=manager_name,
            ))
    snapshot = FifaRankingSnapshot(
        source="fotmob",
        ranking_type="men",
        source_url="https://www.fotmob.com/fifaranking/men",
        ranking_date=date(2026, 6, 1),
    )
    session.add(snapshot)
    session.flush()
    session.add(FifaTeamRanking(
        snapshot_id=snapshot.id,
        canonical_team_id=home.id,
        rank=4,
        team_name="England",
        points=Decimal("1800.0"),
        mapping_status="MAPPED",
    ))
    session.add(FifaTeamRanking(
        snapshot_id=snapshot.id,
        canonical_team_id=away.id,
        rank=12,
        team_name="Croatia",
        points=Decimal("1650.0"),
        mapping_status="MAPPED",
    ))
    if odds:
        odds_snapshot_at = datetime.utcnow()
        session.add_all([
            MatchOdds(
                match_id=match.id,
                source="1xbet",
                bookmaker="1xBet",
                market="h2h",
                home_odds=Decimal("2.10"),
                draw_odds=Decimal("3.40"),
                away_odds=Decimal("3.20"),
                fetched_at=odds_snapshot_at,
            ),
            MatchOdds(
                match_id=match.id,
                source="1xbet",
                bookmaker="1xBet",
                market="totals",
                home_odds=Decimal("1.90"),
                away_odds=Decimal("1.95"),
                over_under_line=2.5,
                fetched_at=odds_snapshot_at,
            ),
            MatchOdds(
                match_id=match.id,
                source="1xbet",
                bookmaker="1xBet",
                market="btts",
                home_odds=Decimal("1.85"),
                away_odds=Decimal("1.90"),
                fetched_at=odds_snapshot_at,
            ),
        ])
    session.commit()
    return match


def test_audit_pass_when_all_links_exist(session):
    match = seed_graph(session)

    audit = build_audit(session, match.id)

    assert audit["result"] == "PASS"
    assert audit["failures"] == []
    assert audit["lineup"]["total_players"] == 2
    assert audit["player_stats"]["duplicate_player_stats"] == 0


def test_audit_fails_when_fotmob_match_id_missing(session):
    match = seed_graph(session, fotmob_match=False)

    audit = build_audit(session, match.id)

    assert audit["result"] == "FAIL"
    assert "FOTMOB_MATCH_ID_MISSING" in audit["failures"]


def test_audit_fails_when_whoscored_url_missing(session):
    match = seed_graph(session, whoscored_url=False)

    audit = build_audit(session, match.id)

    assert audit["result"] == "FAIL"
    assert "WHOSCORED_URL_MISSING" in audit["failures"]


def test_audit_warns_when_manager_profile_missing(session):
    match = seed_graph(session, manager_profiles=False)

    audit = build_audit(session, match.id)

    assert audit["result"] == "WARN"
    assert "HOME_MANAGER_PROFILE_MISSING" in audit["warnings"]
    assert "AWAY_MANAGER_PROFILE_MISSING" in audit["warnings"]


def test_audit_allows_empty_previous_meetings_when_validated_form_exists(session):
    match = seed_graph(session, previous_meetings=False)

    audit = build_audit(session, match.id)

    assert audit["result"] == "WARN"
    assert "HISTORY_PREVIOUS_MEETINGS_INCOMPLETE" not in audit["failures"]
    assert "HISTORY_PREVIOUS_MEETINGS_EMPTY" in audit["warnings"]
    assert audit["ready_for_ui"] is True


def test_audit_warns_when_1xbet_odds_missing(session):
    match = seed_graph(session, odds=False)

    audit = build_audit(session, match.id)

    assert audit["result"] == "WARN"
    assert "ODDS_1XBET_MISSING" in audit["warnings"]
    assert audit["odds"]["status"] == "NOT_AVAILABLE"


def test_audit_fails_when_player_stats_do_not_join_lineup(session):
    match = seed_graph(session, stats_join=False)

    audit = build_audit(session, match.id)

    assert audit["result"] == "FAIL"
    assert "FOTMOB_PLAYER_STATS_WITHOUT_LINEUP" in audit["failures"]
