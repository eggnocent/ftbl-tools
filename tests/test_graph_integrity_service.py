from __future__ import annotations

from datetime import datetime

from backend.models.database import FotMobMatchPlayerStats, PlayerStats
from backend.services.graph_integrity_service import audit_match_graph
from tests.test_audit_match_graph_integrity import seed_graph, session


def _add_player_stats_for_lineup(session, match, *, tier: str = "heuristic") -> None:
    lineup_rows = session.query(FotMobMatchPlayerStats).filter(
        FotMobMatchPlayerStats.match_id == str(match.id)
    ).all()
    for idx, row in enumerate(lineup_rows, start=1):
        session.add(PlayerStats(
            player_id=idx,
            player_name=row.player_name,
            team_name=match.home_team if row.side == "home" else match.away_team,
            canonical_team_id=row.canonical_team_id,
            fotmob_team_id=row.fotmob_team_id,
            fotmob_player_id=row.fotmob_player_id,
            fotmob_mapping_tier=tier,
            source="fotmob",
            appearances=10,
            minutes=900,
        ))
    session.commit()


def _make_profile_stats_prematch_safe(session, match) -> None:
    session.query(FotMobMatchPlayerStats).filter(
        FotMobMatchPlayerStats.match_id == str(match.id)
    ).update(
        {
            FotMobMatchPlayerStats.source: "fotmob_player_profile",
            FotMobMatchPlayerStats.minutes_played: None,
            FotMobMatchPlayerStats.scraped_at: datetime(2026, 6, 17, 12, 0, 0),
        },
        synchronize_session=False,
    )
    session.commit()


def test_service_returns_real_result_for_match_with_data(session):
    match = seed_graph(session)

    audit = audit_match_graph(session, match.id, strict=False)

    assert audit["result"] in {"PASS", "WARN", "FAIL"}
    assert audit["result"] != "UNAVAILABLE"
    assert audit["ready_for_ui"] is True
    assert "details" in audit


def test_player_heuristic_shadow_only_warns_not_fails(session):
    match = seed_graph(session)
    _make_profile_stats_prematch_safe(session, match)
    _add_player_stats_for_lineup(session, match, tier="heuristic")

    audit = audit_match_graph(session, match.id, strict=False)

    assert "PLAYER_PROVIDER_EXACT_COVERAGE_LOW" in audit["warnings"]
    assert "PLAYER_FEATURE_SHADOW_ONLY" in audit["warnings"]
    assert "PLAYER_FEATURE_SHADOW_ONLY" not in audit["failures"]
    assert audit["result"] == "WARN"
    assert audit["ready_for_prediction_production"] is False


def test_post_kickoff_player_stats_blocked_warns_not_fails(session):
    match = seed_graph(session)
    _add_player_stats_for_lineup(session, match, tier="heuristic")

    audit = audit_match_graph(session, match.id, strict=False)

    assert "PLAYER_POST_KICKOFF_BLOCKED" in audit["warnings"]
    assert "PLAYER_POST_KICKOFF_BLOCKED" not in audit["failures"]
    assert audit["result"] == "WARN"
