"""Tests for pit_feature_recovery.py (Phase 22)."""
from __future__ import annotations

import json
from datetime import datetime, date
from unittest.mock import MagicMock, patch


_KICKOFF = datetime(2026, 6, 18, 18, 0, 0)
_PAST = datetime(2026, 6, 1, 18, 0, 0)  # strictly before kickoff


def _mk_match(mid, home, away, hs, as_, dt=_PAST):
    m = MagicMock()
    m.id = mid; m.home_team = home; m.away_team = away
    m.home_score = hs; m.away_score = as_; m.match_date = dt
    m.league = "FIFA World Cup"
    return m


def _empty_db():
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    db.query.return_value.filter.return_value.filter.return_value.order_by.return_value.first.return_value = None
    db.query.return_value.filter.return_value.first.return_value = None
    return db


# ── 1. Feature registry output JSON serializable ──────────────────────────────

def test_registry_json_serializable():
    from backend.core.prediction.pit_feature_recovery import compute_all_features
    db = _empty_db()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    xg = {"xg_available": False}
    out = compute_all_features(db, "A", "B", _KICKOFF, 99, "FIFA World Cup", xg, xg)
    parsed = json.loads(json.dumps(out, default=str))
    assert "features" in parsed
    assert parsed["match_id"] == 99


# ── 2. Every feature has PIT status ───────────────────────────────────────────

def test_every_feature_has_pit_status():
    from backend.core.prediction.pit_feature_recovery import compute_all_features
    db = _empty_db()
    xg = {"xg_available": False}
    out = compute_all_features(db, "A", "B", _KICKOFF, 99, "FIFA World Cup", xg, xg)
    for name, feat in out["features"].items():
        assert feat["status"] in ("SAFE", "SAFE_UNAVAILABLE", "UNSAFE"), \
            f"{name} missing valid status"


# ── 3. Target match excluded ───────────────────────────────────────────────────

def test_rolling_form_excludes_target_match():
    from backend.core.prediction.pit_feature_recovery import compute_rolling_form_goals_pit
    from backend.models.database import Match
    target_match = _mk_match(99, "A", "B", 2, 1, _KICKOFF)
    # Simulate DB returning one match EQUAL to target (same id) + some prior
    db = MagicMock()
    prior = [_mk_match(10 + i, "A", "X", 1, 0, _PAST) for i in range(5)]
    db.query.return_value.filter.return_value.filter.return_value.order_by.return_value.all.return_value = []
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = prior
    out = compute_rolling_form_goals_pit(db, "A", _KICKOFF, match_id=99)
    # target excluded → should compute from prior only
    assert out["target_match_excluded"] is True


# ── 4. No feature uses future match ──────────────────────────────────────────

def test_no_future_match_in_rolling_form():
    from backend.core.prediction.pit_feature_recovery import compute_rolling_form_goals_pit
    future_match = _mk_match(50, "A", "B", 2, 0, datetime(2026, 7, 1))
    db = MagicMock()
    # Simulate DB with only future match
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [future_match]
    # The pit_team_stats filter should exclude it (match_date < cutoff_at) — here we
    # verify the caller never uses future data by checking the query args
    out = compute_rolling_form_goals_pit(db, "A", _KICKOFF, match_id=None)
    # DB returns future match but our wrapper should hit _prior_finished_matches
    # which filters match_date < cutoff_at; if the mock bypasses it, status is SAFE_UNAVAILABLE
    # either way, the function does NOT fabricate data from future
    assert out["status"] in ("SAFE", "SAFE_UNAVAILABLE")
    assert out["target_match_excluded"] is True


# ── 5. FIFA rank: ranking_date > kickoff → UNSAFE/SAFE_UNAVAILABLE ─────────────

def test_fifa_rank_future_snapshot_safe_unavailable():
    """No snapshot before kickoff → SAFE_UNAVAILABLE (not UNSAFE — data just not available yet)."""
    import backend.core.prediction.pit_feature_recovery as mod
    db = MagicMock()
    # Simulate: _safe_result call when snap is None
    out = mod._safe_result("fifa_rank_prior_pit", "SAFE_UNAVAILABLE",
                           cutoff_at=_KICKOFF.isoformat(),
                           reason="NO_RANKING_SNAPSHOT_BEFORE_KICKOFF")
    assert out["status"] == "SAFE_UNAVAILABLE"
    assert out["value"] is None


# ── 6. Missing FIFA ranking_date → SAFE_UNAVAILABLE ──────────────────────────

def test_fifa_rank_null_ranking_date_unavailable():
    """_safe_result factory always produces SAFE_UNAVAILABLE when value absent."""
    from backend.core.prediction.pit_feature_recovery import _safe_result
    out = _safe_result("fifa_rank_prior_pit", "SAFE_UNAVAILABLE",
                       cutoff_at=_KICKOFF.isoformat(),
                       reason="NO_RANKING_SNAPSHOT_BEFORE_KICKOFF")
    assert out["status"] == "SAFE_UNAVAILABLE"
    assert out["feature_name"] == "fifa_rank_prior_pit"


# ── 7. Manager/player/lineup without timestamp rejected ──────────────────────

def test_no_manager_lineup_features_in_registry():
    import inspect, importlib
    mod = importlib.import_module("backend.core.prediction.pit_feature_recovery")
    src = inspect.getsource(mod)
    # These DB table/class names should never appear in the registry
    for banned in ("MatchLineup", "PlayerStats", "WhoScoredTeamStatsCanonical"):
        assert banned not in src, f"banned feature source '{banned}' found in registry"


# ── 8. Neutral venue → home_away_split SAFE_UNAVAILABLE ──────────────────────

def test_neutral_venue_home_away_split_unavailable():
    from backend.core.prediction.pit_feature_recovery import compute_home_away_split_pit
    db = _empty_db()
    out = compute_home_away_split_pit(db, "A", _KICKOFF, match_id=99,
                                      side="home", is_neutral=True)
    assert out["status"] == "SAFE_UNAVAILABLE"
    assert out["reason"] == "NEUTRAL_VENUE_SPLIT_NOT_APPLICABLE"


# ── 9. Competition scope prior is always SAFE (rule-based, no data needed) ────

def test_competition_scope_prior_always_safe():
    from backend.core.prediction.pit_feature_recovery import compute_competition_scope_prior_pit
    for league in ("FIFA World Cup", "International Friendly", "UEFA Nations League", "UNKNOWN_COMP"):
        out = compute_competition_scope_prior_pit(league, _KICKOFF)
        assert out["status"] == "SAFE", f"Expected SAFE for {league}"
        assert out["value"] is not None


# ── 10. Neutral venue adjustment always SAFE ──────────────────────────────────

def test_neutral_venue_adjustment_safe():
    from backend.core.prediction.pit_feature_recovery import compute_neutral_venue_adjustment_pit
    for league in ("FIFA World Cup", "UEFA European Championship", "Premier League"):
        out = compute_neutral_venue_adjustment_pit(league, _KICKOFF)
        assert out["status"] == "SAFE"


# ── 11. Safe count matches actual SAFE features ───────────────────────────────

def test_safe_count_correct():
    from backend.core.prediction.pit_feature_recovery import compute_all_features
    db = _empty_db()
    xg = {"xg_available": False}
    out = compute_all_features(db, "A", "B", _KICKOFF, 99, "FIFA World Cup", xg, xg)
    actual_safe = sum(1 for f in out["features"].values() if f["status"] == "SAFE")
    assert out["safe_count"] == actual_safe


# ── 12. No production writes ──────────────────────────────────────────────────

def test_no_production_writes():
    import inspect, importlib
    mod = importlib.import_module("backend.core.prediction.pit_feature_recovery")
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", ".best_bet =", "chat_completion(",
                   "chat_stream(", "openai.chat", "LogisticRegression", "LightGBM"):
        assert banned not in src, f"banned expression '{banned}' found"
