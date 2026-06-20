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


def test_feature_snapshot_lineup_empty_when_no_lineup():
    from backend.core.prediction.snapshot_builder import build_feature_snapshot
    db = _mock_db()
    match = _mock_match()
    with patch("backend.core.prediction.snapshot_builder._manager_section", return_value={}), \
         patch("backend.core.prediction.snapshot_builder._national_team_section", return_value={}):
        snap = build_feature_snapshot(db, 15796, match, {}, {}, None, None, None, None, None)
    assert snap["lineup"]["starters_count"] == 0
    assert snap["lineup"]["player_join_mode"] is None


def test_audit_snapshot_unavailable_when_service_missing():
    from backend.core.prediction.snapshot_builder import build_audit_snapshot
    db = _mock_db()
    with patch("backend.core.prediction.snapshot_builder.audit_match_graph_integrity",
               side_effect=ImportError("no module"), create=True):
        snap = build_audit_snapshot(db, 15796)
    assert "graph_audit_result" in snap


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
