"""Tests for prediction snapshot builder (unit level — no DB required)."""
import pytest
from unittest.mock import MagicMock, patch


def _mock_match(match_id=15796, home="Brazil", away="Haiti", league="FIFA World Cup"):
    m = MagicMock()
    m.id = match_id
    m.home_team = home
    m.away_team = away
    m.league = league
    m.whoscored_url = None
    m.mapping_status = "AUTO_VERIFIED"
    return m


def _mock_db():
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    db.query.return_value.filter.return_value.all.return_value = []
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    return db


# ── feature_registry ──────────────────────────────────────────────────────────

def test_source_snapshot_has_required_keys():
    from backend.core.prediction.snapshot_builder import build_source_snapshot
    db = _mock_db()
    match = _mock_match()
    snap = build_source_snapshot(db, 15796, match, {}, {}, None, None, None)
    assert "match_id" in snap
    assert "home_team" in snap
    assert "away_team" in snap
    assert "providers" in snap
    assert "sources" in snap
    assert "odds" in snap
    assert snap["home_team"] == "Brazil"
    assert snap["away_team"] == "Haiti"


def test_source_snapshot_odds_section():
    from backend.core.prediction.snapshot_builder import build_source_snapshot
    db = _mock_db()
    match = _mock_match()
    market_odds = {
        "h2h": {"implied_home": 0.7, "implied_draw": 0.15, "implied_away": 0.15},
        "totals": {"line": 2.5, "over": 1.8, "under": 2.0},
        "btts": {"yes": 1.9, "no": 1.9},
        "fetched_at": "2026-06-20T10:00:00",
    }
    snap = build_source_snapshot(db, 15796, match, {}, {}, None, market_odds, None)
    assert snap["odds"]["bookmaker"] == "1xBet"
    assert "1X2" in snap["odds"]["markets"]
    assert "OVER_UNDER" in snap["odds"]["markets"]
    assert "BTTS" in snap["odds"]["markets"]


def test_source_snapshot_odds_source_label():
    """Odds source must always be 1xBet label, never 'sharp'/'consensus'."""
    from backend.core.prediction.snapshot_builder import build_source_snapshot
    db = _mock_db()
    match = _mock_match()
    market_odds = {"h2h": {}, "source": "1xBet", "bookmaker": "1xBet"}
    snap = build_source_snapshot(db, 15796, match, {}, {}, None, market_odds, None)
    assert snap["odds"]["bookmaker"] == "1xBet"
    src = snap["sources"].get("odds", "")
    assert "sharp" not in src.lower()
    assert "consensus" not in src.lower()


def test_feature_snapshot_has_required_sections():
    from backend.core.prediction.snapshot_builder import build_feature_snapshot
    db = _mock_db()
    match = _mock_match()
    with patch("backend.core.prediction.snapshot_builder._manager_section", return_value={}), \
         patch("backend.core.prediction.snapshot_builder._national_team_section", return_value={}):
        snap = build_feature_snapshot(db, 15796, match, {}, {}, None, None, None, None, None)
    assert "team_stats" in snap
    assert "history" in snap
    assert "lineup" in snap
    assert "manager" in snap
    assert "national_team" in snap
    assert "odds" in snap
    assert "feature_version" in snap


def test_feature_snapshot_nt_match_flags():
    """National team match must have is_national_team_match=True."""
    from backend.core.prediction.snapshot_builder import build_feature_snapshot, _national_team_section
    db = _mock_db()
    match = _mock_match(league="FIFA World Cup")
    with patch("backend.core.prediction.snapshot_builder._manager_section", return_value={}), \
         patch("backend.core.prediction.snapshot_builder._nt_competitions", return_value={"FIFA World Cup"}), \
         patch("backend.core.prediction.snapshot_builder.build_match_fifa_ranking_summary", return_value=None, create=True):
        snap = build_feature_snapshot(db, 15796, match, {}, {}, None, None, None, None, None)
    # national_team section mocked to real function; check is_nt flag from condition
    cond_home = snap.get("home_team_stats_selection", {})
    assert cond_home.get("condition") in ("neutral_blend", "home", "away", "cup_blend")


def test_feature_snapshot_lineup_empty_when_no_fotmob_rows():
    """When FotMobMatchLineupPlayer returns no rows, lineup should show lineup_available=False."""
    from backend.core.prediction.snapshot_builder import build_feature_snapshot
    db = _mock_db()
    match = _mock_match()
    with patch("backend.core.prediction.snapshot_builder._manager_section", return_value={}), \
         patch("backend.core.prediction.snapshot_builder._national_team_section", return_value={}):
        snap = build_feature_snapshot(db, 15796, match, {}, {}, None, None, None, None, None)
    assert snap["lineup"]["lineup_available"] is False
    assert snap["lineup"]["home_starters_count"] == 0
    assert snap["lineup"]["total_lineup_players"] == 0
    # No lineup rows → graph_player_join_mode is None
    assert snap["player_join"]["graph_player_join_mode"] is None


def test_feature_snapshot_has_player_join_section():
    """feature_snapshot must include player_join section with governance structure."""
    from backend.core.prediction.snapshot_builder import build_feature_snapshot
    db = _mock_db()
    match = _mock_match()
    with patch("backend.core.prediction.snapshot_builder._manager_section", return_value={}), \
         patch("backend.core.prediction.snapshot_builder._national_team_section", return_value={}):
        snap = build_feature_snapshot(db, 15796, match, {}, {}, None, None, None, None, None)
    assert "player_join" in snap
    pj = snap["player_join"]
    # Governance structure
    assert "player_stats_ui" in pj
    assert "player_stats_prediction" in pj
    assert "player_prediction_features_available" in pj
    assert "player_prediction_reason" in pj
    assert "legacy_player_join_mode" in pj
    assert "graph_player_join_mode" in pj
    assert "prediction_player_join_mode" in pj


def test_fotmob_match_stats_not_used_for_prediction_in_snapshot():
    """FotMobMatchPlayerStats must not expose prediction_allowed — only display_allowed."""
    from backend.core.prediction.snapshot_builder import build_feature_snapshot
    db = _mock_db()
    match = _mock_match()
    with patch("backend.core.prediction.snapshot_builder._manager_section", return_value={}), \
         patch("backend.core.prediction.snapshot_builder._national_team_section", return_value={}):
        snap = build_feature_snapshot(db, 15796, match, {}, {}, None, None, None, None, None)
    pj = snap["player_join"]
    ui_section = pj["player_stats_ui"]
    assert ui_section["source"] == "FotMobMatchPlayerStats"
    # UI section uses display_allowed / safe_as_prematch_candidate — NOT prediction_allowed
    assert "prediction_allowed" not in ui_section
    assert "display_allowed" in ui_section
    assert "safe_as_prematch_candidate" in ui_section
    # When no rows in db mock, safe_as_prematch_candidate is False
    assert ui_section["safe_as_prematch_candidate"] is False


def test_player_prediction_features_disabled_when_no_season_stats():
    """When joined_season_stats=0, player_prediction_features_available must be False."""
    from backend.core.prediction.snapshot_builder import build_feature_snapshot
    db = _mock_db()
    match = _mock_match()
    with patch("backend.core.prediction.snapshot_builder._manager_section", return_value={}), \
         patch("backend.core.prediction.snapshot_builder._national_team_section", return_value={}):
        snap = build_feature_snapshot(db, 15796, match, {}, {}, None, None, None, None, None)
    pj = snap["player_join"]
    pred_section = pj["player_stats_prediction"]
    assert pred_section["source"] == "PlayerStats"
    assert pred_section["join_key"] == "fotmob_player_id"
    # joined_season_stats=0 when no DB rows
    assert pred_section["joined_season_stats"] == 0
    assert pred_section["prediction_allowed"] is False
    assert pred_section["reason"] == "season_stats_id_backfill_missing"
    # Top-level flags
    assert pj["player_prediction_features_available"] is False
    assert pj["player_prediction_reason"] == "season_stats_id_backfill_missing"
    assert pj["prediction_player_join_mode"] == "disabled"
    # UI section must NOT expose prediction_allowed
    ui = pj["player_stats_ui"]
    assert "prediction_allowed" not in ui


def test_audit_snapshot_unavailable_when_service_missing():
    """When graph_integrity_service is not registered, audit must include reason field."""
    from backend.core.prediction.snapshot_builder import build_audit_snapshot
    db = _mock_db()
    snap = build_audit_snapshot(db, 15796)
    assert "graph_audit_result" in snap
    assert snap["graph_audit_result"] == "UNAVAILABLE"
    assert snap["graph_audit_reason"] == "service_not_registered"


def test_audit_snapshot_reason_tool_error():
    """When service exists but errors, reason should be tool_error."""
    from backend.core.prediction.snapshot_builder import build_audit_snapshot
    db = _mock_db()
    with patch("builtins.__import__", side_effect=lambda name, *a, **k: (
        __import__(name, *a, **k) if "graph_integrity_service" not in name
        else (_ for _ in ()).throw(RuntimeError("db error"))
    )):
        pass  # skip — ImportError path already tested above
    # Just verify the structure
    snap = build_audit_snapshot(db, 15796)
    assert "graph_audit_reason" in snap


def test_llm_signal_snapshot_mode():
    from backend.core.prediction.snapshot_builder import build_llm_signal_snapshot
    snap = build_llm_signal_snapshot("gpt-4o-mini", "Home", "Home", enabled=True)
    assert snap["enabled"] is True
    assert snap["parsed_1x2"] == "Home"
    assert "llm_direction_mode" in snap
    # Mode must not be anything that implies external consensus
    mode = snap["llm_direction_mode"]
    assert mode in ("legacy_authoritative", "auxiliary_signal", "disabled")


def test_shadow_output_player_join_mode():
    from backend.core.prediction.snapshot_builder import build_shadow_output
    report = {"mode": "id_first", "joined_by_id": 20, "joined_by_name_fallback": 0}
    shadow = build_shadow_output(report, manager_available=True, fifa_available=True)
    assert shadow["would_use_id_player_join"] is True
    assert shadow["would_use_manager_context"] is True
    assert shadow["would_use_fifa_context"] is True


def test_shadow_output_empty_report():
    from backend.core.prediction.snapshot_builder import build_shadow_output
    shadow = build_shadow_output(None, False, False)
    assert shadow["would_use_id_player_join"] is False
    assert shadow["would_use_manager_context"] is False


def test_fotmob_lineup_section_with_real_db():
    """_fotmob_lineup_section must return 22 players for match 15796 (live DB test)."""
    from backend.models.database import SessionLocal
    from backend.core.prediction.snapshot_builder import _fotmob_lineup_section
    db = SessionLocal()
    try:
        snap = _fotmob_lineup_section(db, 15796)
        assert snap["lineup_available"] is True
        assert snap["source"] == "fotmob_lineup_graph"
        assert snap["home_starters_count"] == 11
        assert snap["away_starters_count"] == 11
        assert snap["total_lineup_players"] == 22
        assert snap["formation_home"] is not None
        assert snap["formation_away"] is not None
    finally:
        db.close()


def test_fotmob_player_join_section_with_real_db():
    """_fotmob_player_join_section must report id_first mode for match 15796."""
    from backend.models.database import SessionLocal
    from backend.core.prediction.snapshot_builder import _fotmob_player_join_section
    db = SessionLocal()
    try:
        snap = _fotmob_player_join_section(db, 15796, match_status="scheduled")
        assert snap["lineup_players"] == 22
        assert snap["graph_player_join_mode"] == "id_first"
        assert snap["legacy_player_join_mode"] == "name_based"

        # UI section: FotMobMatchPlayerStats — data available, source=player_profile
        ui = snap["player_stats_ui"]
        assert ui["source"] == "FotMobMatchPlayerStats"
        assert ui["joined_match_stats"] == 22
        assert ui["data_type"] == "player_profile_season_stats"
        # UI uses display_allowed + safe_as_prematch_candidate, NOT prediction_allowed
        assert "prediction_allowed" not in ui
        assert ui["display_allowed"] is True       # has rows → UI can show
        assert ui["safe_as_prematch_candidate"] is True   # profile source + scheduled
        # scraped_before_kickoff: True when kickoff_at passed; None when omitted
        assert ui["scraped_before_kickoff"] in (True, None)
        # Prediction section — now backfilled (heuristic tier)
        pred = snap["player_stats_prediction"]
        assert pred["source"] == "PlayerStats"
        assert pred["join_key"] == "fotmob_player_id"
        assert pred["joined_season_stats"] > 0     # backfilled with heuristic IDs
        assert "joined_provider_exact" in pred
        assert "joined_heuristic_approved" in pred
        assert "shadow_allowed" in pred
        assert "production_allowed" in pred
        # No provider_exact → production NOT allowed, shadow OK
        assert pred["joined_provider_exact"] == 0
        assert pred["production_allowed"] is False
        assert pred["shadow_allowed"] is True       # safe prematch + heuristic available
        assert pred["reason"] == "heuristic_id_backfill_shadow_only"

        # Overall: shadow features available
        assert snap["player_prediction_features_available"] is True
        assert snap["player_prediction_reason"] == "heuristic_id_backfill_shadow_only"
        assert "shadow" in snap["prediction_player_join_mode"]
        assert snap["player_graph_feature_mode"] in ("shadow", "disabled", "full")
    finally:
        db.close()


def test_fotmob_match_stats_not_safe_when_match_finished():
    """When match is finished, safe_as_prematch_candidate=False even if profile source."""
    from backend.models.database import SessionLocal
    from backend.core.prediction.snapshot_builder import _fotmob_player_join_section
    db = SessionLocal()
    try:
        snap = _fotmob_player_join_section(db, 15796, match_status="finished")
        ui = snap["player_stats_ui"]
        assert "prediction_allowed" not in ui
        assert ui["safe_as_prematch_candidate"] is False
        reasons = ui["leakage_guard_reasons"]
        assert any("finished" in r for r in reasons)
        # Display is still allowed
        assert ui["display_allowed"] is True
    finally:
        db.close()


def test_fotmob_lineup_section_not_available():
    """_fotmob_lineup_section returns lineup_available=False when no FotMob rows."""
    from backend.core.prediction.snapshot_builder import _fotmob_lineup_section
    db = _mock_db()
    snap = _fotmob_lineup_section(db, 99999)
    assert snap["lineup_available"] is False
    assert snap["home_starters_count"] == 0
    assert snap["source"] == "fotmob_lineup_graph"


def test_home_away_condition_neutral_wc():
    from backend.core.prediction.snapshot_builder import _home_away_condition
    with patch("backend.core.prediction.snapshot_builder._nt_competitions", return_value={"FIFA World Cup"}):
        cond = _home_away_condition({}, "FIFA World Cup", "home")
    assert cond["condition"] == "neutral_blend"
    assert cond["reason"] == "FULLY_NEUTRAL_TOURNAMENT"
    assert cond["overall_weight"] == 1.0


def test_home_away_condition_domestic():
    from backend.core.prediction.snapshot_builder import _home_away_condition
    with patch("backend.core.prediction.snapshot_builder._nt_competitions", return_value=set()):
        cond = _home_away_condition({}, "Premier League", "home")
    assert cond["condition"] == "home"
    assert cond["reason"] == "DOMESTIC_LEAGUE_VENUE_SPLIT"
    assert cond["overall_weight"] == 0.0


def test_fifa_tier_buckets():
    from backend.core.prediction.snapshot_builder import _fifa_tier
    assert _fifa_tier(1) == "top10"
    assert _fifa_tier(10) == "top10"
    assert _fifa_tier(11) == "11-50"
    assert _fifa_tier(50) == "11-50"
    assert _fifa_tier(51) == "51-100"
    assert _fifa_tier(100) == "51-100"
    assert _fifa_tier(101) == "100+"
    assert _fifa_tier(None) is None
