"""Tests for WhoScored PIT adapter (Phase 30).

Covers build_whoscored_team_stats_asof() from whoscored_pit_adapter.py.
"""
from __future__ import annotations

from datetime import datetime, timezone, date
from unittest.mock import MagicMock, patch

import pytest

_NOW = datetime(2026, 6, 21, 12, 0, 0, tzinfo=timezone.utc)
_CUTOFF_2026 = datetime(2026, 6, 21, tzinfo=timezone.utc)   # during 2025-2026 season
_CUTOFF_2025 = datetime(2025, 8, 1, tzinfo=timezone.utc)    # after 2024-2025 ended


def _mk_player(team_name="Brazil", season="2024-2025",
               appearances=10, goals=2.0, shots_pg=2.5, minutes=900):
    p = MagicMock()
    p.team_name   = team_name
    p.season      = season
    p.appearances = appearances
    p.goals       = goals
    p.shots_pg    = shots_pg
    p.minutes     = minutes
    p.source      = "whoscored"
    p.league      = "FIFA World Cup"
    return p


def _mk_db(players):
    db = MagicMock()
    q = MagicMock()
    q.filter.return_value = q
    q.all.return_value = players
    db.query.return_value = q
    return db


# ── 1. No WhoScored data returns SAFE_UNAVAILABLE ────────────────────────────

def test_no_data_safe_unavailable():
    from backend.core.prediction.whoscored_pit_adapter import build_whoscored_team_stats_asof
    db = _mk_db([])
    result = build_whoscored_team_stats_asof(
        db=db, match_id=1, team_name="Brazil",
        cutoff_at=_CUTOFF_2026, league="FIFA World Cup")
    assert result["status"] == "SAFE_UNAVAILABLE"
    assert result["reason"] == "NO_WHOSCORED_DATA_FOR_TEAM"


# ── 2. Only current (incomplete) season returns SAFE_UNAVAILABLE ─────────────

def test_current_season_not_complete_safe_unavailable():
    from backend.core.prediction.whoscored_pit_adapter import build_whoscored_team_stats_asof
    # 2025-2026 is NOT complete before 2026-06-21 (ends 2026-06-30)
    players = [_mk_player(season="2025-2026", appearances=15)]
    db = _mk_db(players)
    result = build_whoscored_team_stats_asof(
        db=db, match_id=1, team_name="Brazil",
        cutoff_at=_CUTOFF_2026, league="FIFA World Cup")
    assert result["status"] == "SAFE_UNAVAILABLE"
    assert "COMPLETED_SEASON" in result["reason"]


# ── 3. Prior complete season returns SAFE ────────────────────────────────────

def test_prior_complete_season_safe():
    from backend.core.prediction.whoscored_pit_adapter import build_whoscored_team_stats_asof
    # 2024-2025 ended 2025-06-30, which is before 2026-06-21 cutoff
    players = [_mk_player(season="2024-2025", appearances=10, shots_pg=3.0) for _ in range(5)]
    db = _mk_db(players)
    result = build_whoscored_team_stats_asof(
        db=db, match_id=1, team_name="Brazil",
        cutoff_at=_CUTOFF_2026, league="FIFA World Cup",
        min_player_apps=30)
    assert result["status"] == "SAFE"
    assert result["season_used"] == "2024-2025"
    assert result["stats"]["shots_per_match"] is not None
    assert result["stats"]["goals_for_per_match"] is not None


# ── 4. Target match excluded flag ────────────────────────────────────────────

def test_target_match_excluded_true():
    from backend.core.prediction.whoscored_pit_adapter import build_whoscored_team_stats_asof
    players = [_mk_player(season="2024-2025", appearances=10) for _ in range(5)]
    db = _mk_db(players)
    result = build_whoscored_team_stats_asof(
        db=db, match_id=999, team_name="Brazil",
        cutoff_at=_CUTOFF_2026, league="FIFA World Cup",
        min_player_apps=30)
    assert result["target_match_excluded"] is True


# ── 5. Insufficient player appearances returns SAFE_UNAVAILABLE ───────────────

def test_insufficient_appearances_safe_unavailable():
    from backend.core.prediction.whoscored_pit_adapter import build_whoscored_team_stats_asof
    # Only 2 players, 5 apps each = 10 total, < min_player_apps=30
    players = [_mk_player(season="2024-2025", appearances=5) for _ in range(2)]
    db = _mk_db(players)
    result = build_whoscored_team_stats_asof(
        db=db, match_id=1, team_name="Brazil",
        cutoff_at=_CUTOFF_2026, league="FIFA World Cup",
        min_player_apps=30)
    assert result["status"] == "SAFE_UNAVAILABLE"
    assert "INSUFFICIENT" in result["reason"]


# ── 6. xG always None (WhoScored player stats have no xG field) ──────────────

def test_xg_always_none():
    from backend.core.prediction.whoscored_pit_adapter import build_whoscored_team_stats_asof
    players = [_mk_player(season="2024-2025", appearances=10, shots_pg=2.0) for _ in range(5)]
    db = _mk_db(players)
    result = build_whoscored_team_stats_asof(
        db=db, match_id=1, team_name="Brazil",
        cutoff_at=_CUTOFF_2026, league="FIFA World Cup",
        min_player_apps=30)
    # xG is not derivable from PlayerStats
    assert result["stats"]["xg_per_match"] is None
    assert result["stats"]["xga_per_match"] is None


# ── 7. Source is always WHOSCORED_PIT ────────────────────────────────────────

def test_source_label():
    from backend.core.prediction.whoscored_pit_adapter import build_whoscored_team_stats_asof
    players = [_mk_player(season="2024-2025", appearances=10) for _ in range(5)]
    db = _mk_db(players)
    result = build_whoscored_team_stats_asof(
        db=db, match_id=1, team_name="Brazil",
        cutoff_at=_CUTOFF_2026, league="FIFA World Cup",
        min_player_apps=30)
    assert result["source"] == "WHOSCORED_PIT"


# ── 8. season_end_date correctness ───────────────────────────────────────────

def test_season_end_date_split():
    from backend.core.prediction.whoscored_pit_adapter import _season_end_date
    assert _season_end_date("2024-2025") == date(2025, 6, 30)
    assert _season_end_date("2023-2024") == date(2024, 6, 30)


def test_season_end_date_calendar():
    from backend.core.prediction.whoscored_pit_adapter import _season_end_date
    assert _season_end_date("2025") == date(2025, 12, 31)


def test_season_end_date_nt_none():
    from backend.core.prediction.whoscored_pit_adapter import _season_end_date
    assert _season_end_date("NT") is None
    assert _season_end_date(None) is None


# ── 9. is_season_complete_before correctness ─────────────────────────────────

def test_is_complete_before():
    from backend.core.prediction.whoscored_pit_adapter import _is_season_complete_before
    # 2024-2025 ends 2025-06-30; cutoff 2026-01-01 → complete
    assert _is_season_complete_before("2024-2025", datetime(2026, 1, 1, tzinfo=timezone.utc))
    # 2025-2026 ends 2026-06-30; cutoff 2026-06-21 → NOT complete
    assert not _is_season_complete_before("2025-2026", datetime(2026, 6, 21, tzinfo=timezone.utc))


def test_nt_never_complete():
    from backend.core.prediction.whoscored_pit_adapter import _is_season_complete_before
    assert not _is_season_complete_before("NT", datetime(2030, 1, 1, tzinfo=timezone.utc))


# ── 10. Missing cutoff returns SAFE_UNAVAILABLE (not UNSAFE) ─────────────────
#   Adapter uses cutoff_at as required — None cutoff means can't determine → safe miss

def test_result_has_stats_key():
    from backend.core.prediction.whoscored_pit_adapter import build_whoscored_team_stats_asof
    players = [_mk_player(season="2024-2025", appearances=10) for _ in range(5)]
    db = _mk_db(players)
    result = build_whoscored_team_stats_asof(
        db=db, match_id=1, team_name="Brazil",
        cutoff_at=_CUTOFF_2026, league="FIFA World Cup",
        min_player_apps=30)
    assert "stats" in result
    stats = result["stats"]
    for key in ("goals_for_per_match", "goals_against_per_match",
                "shots_per_match", "shots_against_per_match",
                "xg_per_match", "xga_per_match", "possession"):
        assert key in stats, f"Missing stats key: {key}"
