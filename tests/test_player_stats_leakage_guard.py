"""Tests for player stats leakage guard (governance layer).

Verifies that:
- FotMobMatchPlayerStats match-event fields trigger leakage detection
- Timestamp guard catches scrapes after kickoff
- profile/season stats scraped before kickoff are safe_as_prematch_candidate
- UI display still allowed even when prediction-unsafe
- player_stats_ui does NOT expose 'prediction_allowed'
- player_stats_prediction exposes 'prediction_allowed'
- backfill tool respects trust hierarchy (exact ID trusted, fuzzy = candidate only)
"""
import pytest
from datetime import datetime, timedelta
from unittest.mock import MagicMock


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _make_ms_row(
    fotmob_player_id="111",
    player_name="Test Player",
    source="fotmob",
    minutes_played=None,
    goals=None,
    assists=None,
    shots=None,
    shots_on_target=None,
    xg=None,
    xa=None,
    yellow_cards=None,
    red_cards=None,
    rating=None,
    scraped_at=None,
):
    row = MagicMock()
    row.fotmob_player_id = fotmob_player_id
    row.player_name = player_name
    row.source = source
    row.minutes_played = minutes_played
    row.goals = goals
    row.assists = assists
    row.shots = shots
    row.shots_on_target = shots_on_target
    row.xg = xg
    row.xa = xa
    row.yellow_cards = yellow_cards
    row.red_cards = red_cards
    row.rating = rating
    row.scraped_at = scraped_at
    return row


def _kickoff(delta_hours: float = 3) -> datetime:
    """Kickoff = now + delta_hours."""
    return datetime.now() + timedelta(hours=delta_hours)


# ─────────────────────────────────────────────────────────────────────────────
# _detect_leakage_fields
# ─────────────────────────────────────────────────────────────────────────────

def test_detect_leakage_minutes_played():
    from backend.core.prediction.snapshot_builder import _detect_leakage_fields
    rows = [_make_ms_row(minutes_played=90)]
    leakage = _detect_leakage_fields(rows)
    assert "minutes_played" in leakage


def test_detect_no_leakage_rating_nonzero():
    """rating is a season average in profile scrapes — must NOT trigger leakage."""
    from backend.core.prediction.snapshot_builder import _detect_leakage_fields
    rows = [_make_ms_row(rating=7.5)]
    leakage = _detect_leakage_fields(rows)
    assert "rating" not in leakage


def test_detect_no_leakage_goals_nonzero_alone():
    """goals=2 cannot determine leakage alone (could be season total from profile)."""
    from backend.core.prediction.snapshot_builder import _detect_leakage_fields
    rows = [_make_ms_row(goals=2)]
    leakage = _detect_leakage_fields(rows)
    # goals/xg/assists are schema-ambiguous — not in _MATCH_EVENT_FIELDS
    assert "goals" not in leakage


def test_detect_no_leakage_xg_nonzero_alone():
    """xg alone is schema-ambiguous (season xG from profile page) — not a leakage indicator."""
    from backend.core.prediction.snapshot_builder import _detect_leakage_fields
    rows = [_make_ms_row(xg=0.85)]
    leakage = _detect_leakage_fields(rows)
    assert "xg" not in leakage


def test_detect_no_leakage_when_all_none():
    from backend.core.prediction.snapshot_builder import _detect_leakage_fields
    rows = [_make_ms_row(
        minutes_played=None, goals=None, assists=None, shots=None,
        xg=None, xa=None, rating=None,
    )]
    leakage = _detect_leakage_fields(rows)
    assert leakage == []


def test_detect_ambiguous_fields_only_when_post_kickoff():
    """goals/xg flagged ONLY when scraped after kickoff (timestamp-confirmed leakage)."""
    from backend.core.prediction.snapshot_builder import _detect_ambiguous_field_leakage
    rows = [_make_ms_row(goals=2.0, xg=0.85)]
    # scraped_before_kickoff=True → no flag
    assert _detect_ambiguous_field_leakage(rows, scraped_before_kickoff=True) == []
    # scraped_before_kickoff=None (unknown) → no flag
    assert _detect_ambiguous_field_leakage(rows, scraped_before_kickoff=None) == []
    # scraped_before_kickoff=False → flag
    result = _detect_ambiguous_field_leakage(rows, scraped_before_kickoff=False)
    assert any("goals(post_kickoff)" in r for r in result)


def test_detect_no_leakage_shots_zero():
    """shots=0.0 appears in profile scrapes — must NOT trigger leakage."""
    from backend.core.prediction.snapshot_builder import _detect_leakage_fields
    rows = [_make_ms_row(shots=0.0)]
    leakage = _detect_leakage_fields(rows)
    assert "shots" not in leakage


# ─────────────────────────────────────────────────────────────────────────────
# _check_scraped_before_kickoff
# ─────────────────────────────────────────────────────────────────────────────

def test_scraped_before_kickoff_returns_true():
    from backend.core.prediction.snapshot_builder import _check_scraped_before_kickoff
    ko = _kickoff(3)
    rows = [_make_ms_row(scraped_at=datetime.now())]
    before, _, reason = _check_scraped_before_kickoff(rows, ko)
    assert before is True
    assert reason is None


def test_scraped_after_kickoff_returns_false():
    from backend.core.prediction.snapshot_builder import _check_scraped_before_kickoff
    ko = datetime.now() - timedelta(hours=2)  # kickoff was 2 hours ago
    scraped_now = datetime.now()
    rows = [_make_ms_row(scraped_at=scraped_now)]
    before, _, reason = _check_scraped_before_kickoff(rows, ko)
    assert before is False
    assert reason == "scraped_after_kickoff"


def test_scraped_at_missing_returns_none():
    from backend.core.prediction.snapshot_builder import _check_scraped_before_kickoff
    ko = _kickoff(3)
    rows = [_make_ms_row(scraped_at=None)]
    before, _, reason = _check_scraped_before_kickoff(rows, ko)
    assert before is None
    assert reason == "scraped_at_missing"


def test_kickoff_none_returns_unknown():
    from backend.core.prediction.snapshot_builder import _check_scraped_before_kickoff
    rows = [_make_ms_row(scraped_at=datetime.now())]
    before, _, reason = _check_scraped_before_kickoff(rows, None)
    assert before is None
    assert reason == "kickoff_time_unknown"


# ─────────────────────────────────────────────────────────────────────────────
# _classify_ui_safety  (full composite guard)
# ─────────────────────────────────────────────────────────────────────────────

def test_classify_safe_profile_stats_scheduled():
    """Profile stats + scheduled + scraped before kickoff → safe_as_prematch_candidate=True."""
    from backend.core.prediction.snapshot_builder import _classify_ui_safety
    ko = _kickoff(4)
    rows = [_make_ms_row(source="fotmob", scraped_at=datetime.now())]
    result = _classify_ui_safety(rows, match_status="scheduled", kickoff_at=ko)
    assert result["safe_as_prematch_candidate"] is True
    assert result["display_allowed"] is True
    assert result["data_type"] == "player_profile_season_stats"
    assert result["leakage_guard_reasons"] == []


def test_classify_match_event_stats_triggers_leakage():
    """minutes_played not None → match_event_stats, safe_as_prematch_candidate=False."""
    from backend.core.prediction.snapshot_builder import _classify_ui_safety
    ko = _kickoff(4)
    rows = [_make_ms_row(source="fotmob", minutes_played=90, scraped_at=datetime.now())]
    result = _classify_ui_safety(rows, match_status="scheduled", kickoff_at=ko)
    assert result["safe_as_prematch_candidate"] is False
    assert result["data_type"] == "match_event_stats"
    reasons = result["leakage_guard_reasons"]
    assert any("event_fields_populated" in r for r in reasons)


def test_classify_scraped_after_kickoff_triggers_leakage():
    """Scraped after kickoff → safe_as_prematch_candidate=False even if source=profile."""
    from backend.core.prediction.snapshot_builder import _classify_ui_safety
    ko = datetime.now() - timedelta(hours=1)  # kickoff was 1h ago
    rows = [_make_ms_row(source="fotmob", scraped_at=datetime.now())]
    result = _classify_ui_safety(rows, match_status="scheduled", kickoff_at=ko)
    assert result["safe_as_prematch_candidate"] is False
    assert "scraped_after_kickoff" in result["leakage_guard_reasons"]


def test_classify_match_not_scheduled_triggers_leakage():
    """Finished match → safe_as_prematch_candidate=False even if profile source."""
    from backend.core.prediction.snapshot_builder import _classify_ui_safety
    ko = _kickoff(-2)  # kickoff was 2h ago
    rows = [_make_ms_row(source="fotmob", scraped_at=datetime.now() - timedelta(hours=5))]
    result = _classify_ui_safety(rows, match_status="finished", kickoff_at=ko)
    assert result["safe_as_prematch_candidate"] is False
    reasons = result["leakage_guard_reasons"]
    assert any("finished" in r for r in reasons)


def test_classify_display_allowed_even_when_not_safe():
    """UI display allowed even when safe_as_prematch_candidate=False."""
    from backend.core.prediction.snapshot_builder import _classify_ui_safety
    ko = _kickoff(-1)  # kickoff was 1h ago
    rows = [_make_ms_row(source="fotmob", minutes_played=90, scraped_at=datetime.now())]
    result = _classify_ui_safety(rows, match_status="finished", kickoff_at=ko)
    assert result["display_allowed"] is True
    assert result["safe_as_prematch_candidate"] is False


def test_classify_no_rows_returns_false():
    from backend.core.prediction.snapshot_builder import _classify_ui_safety
    result = _classify_ui_safety([], match_status="scheduled", kickoff_at=_kickoff(3))
    assert result["safe_as_prematch_candidate"] is False
    assert result["display_allowed"] is False
    assert "no_rows" in result["leakage_guard_reasons"]


# ─────────────────────────────────────────────────────────────────────────────
# Snapshot field naming contract
# ─────────────────────────────────────────────────────────────────────────────

def test_player_stats_ui_has_no_prediction_allowed_field():
    """player_stats_ui must NOT expose 'prediction_allowed'."""
    from backend.core.prediction.snapshot_builder import _fotmob_player_join_section
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    snap = _fotmob_player_join_section(db, 99999, match_status="scheduled", kickoff_at=_kickoff(3))
    ui = snap["player_stats_ui"]
    assert "prediction_allowed" not in ui, (
        "player_stats_ui must not expose prediction_allowed — use display_allowed + safe_as_prematch_candidate"
    )


def test_player_stats_ui_exposes_display_allowed():
    from backend.core.prediction.snapshot_builder import _fotmob_player_join_section
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    snap = _fotmob_player_join_section(db, 99999, match_status="scheduled", kickoff_at=_kickoff(3))
    ui = snap["player_stats_ui"]
    assert "display_allowed" in ui
    assert "safe_as_prematch_candidate" in ui


def test_player_stats_prediction_exposes_prediction_allowed():
    from backend.core.prediction.snapshot_builder import _fotmob_player_join_section
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    snap = _fotmob_player_join_section(db, 99999, match_status="scheduled", kickoff_at=_kickoff(3))
    pred = snap["player_stats_prediction"]
    assert "prediction_allowed" in pred


def test_player_stats_ui_has_no_prediction_allowed_in_live_db():
    """Integration test: real DB build must not expose prediction_allowed in ui section."""
    from backend.models.database import SessionLocal
    from backend.core.prediction.snapshot_builder import _fotmob_player_join_section
    db = SessionLocal()
    try:
        snap = _fotmob_player_join_section(db, 15796, match_status="scheduled", kickoff_at=_kickoff(3))
        ui = snap["player_stats_ui"]
        assert "prediction_allowed" not in ui
        assert "display_allowed" in ui
        assert "safe_as_prematch_candidate" in ui
        assert "leakage_guard_reasons" in ui
        assert "scraped_before_kickoff" in ui
        assert "player_stats_scraped_at" in ui
        assert "match_kickoff_at" in ui
    finally:
        db.close()


def test_season_stats_prediction_allowed_false_until_backfill():
    """prediction_allowed in player_stats_prediction must be False until ID backfill."""
    from backend.models.database import SessionLocal
    from backend.core.prediction.snapshot_builder import _fotmob_player_join_section
    db = SessionLocal()
    try:
        snap = _fotmob_player_join_section(db, 15796, match_status="scheduled")
        pred = snap["player_stats_prediction"]
        assert pred["prediction_allowed"] is False
        assert pred["reason"] == "season_stats_id_backfill_missing"
        assert snap["player_prediction_features_available"] is False
        assert snap["prediction_player_join_mode"] == "disabled"
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# 4-sample real-DB verification
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("match_id,expected_ui_players", [
    (15796, 22),   # Brazil vs Haiti — profile stats, scheduled
    (15789, 22),   # Uzbekistan vs Colombia — profile stats, scheduled
    (15787, 22),   # England vs Croatia — profile stats, scheduled
])
def test_sample_matches_ui_display_allowed(match_id, expected_ui_players):
    from backend.models.database import SessionLocal
    from backend.core.prediction.snapshot_builder import _fotmob_player_join_section
    db = SessionLocal()
    try:
        snap = _fotmob_player_join_section(db, match_id, match_status="scheduled", kickoff_at=_kickoff(3))
        ui = snap["player_stats_ui"]
        assert ui["display_allowed"] is True, f"match {match_id}: display should be allowed"
        assert ui["joined_match_stats"] == expected_ui_players
        # prediction must be disabled (no backfill)
        assert snap["player_prediction_features_available"] is False
    finally:
        db.close()


def test_sample_15786_match_event_stats_detected():
    """15786 Portugal vs Congo DR has minutes_played data → must detect leakage."""
    from backend.models.database import SessionLocal
    from backend.core.prediction.snapshot_builder import _fotmob_player_join_section
    db = SessionLocal()
    try:
        snap = _fotmob_player_join_section(db, 15786, match_status="scheduled", kickoff_at=_kickoff(3))
        ui = snap["player_stats_ui"]
        assert ui["data_type"] == "match_event_stats"
        assert ui["safe_as_prematch_candidate"] is False
        # But display is still allowed
        assert ui["display_allowed"] is True
        assert ui["joined_match_stats"] > 0
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# Backfill tool trust hierarchy
# ─────────────────────────────────────────────────────────────────────────────

def test_backfill_dry_run_does_not_commit():
    from backend.tools.backfill_player_stats_fotmob_id import run_backfill
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    db.query.return_value.filter.return_value.limit.return_value.all.return_value = []
    results = run_backfill(db, dry_run=True, limit=0)
    db.commit.assert_not_called()
    assert results["dry_run"] is True


def test_backfill_result_keys():
    from backend.tools.backfill_player_stats_fotmob_id import run_backfill
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    db.query.return_value.filter.return_value.limit.return_value.all.return_value = []
    results = run_backfill(db, dry_run=True, limit=0)
    assert "trusted_backfilled" in results
    assert "candidate_only" in results
    assert "no_match" in results


def test_backfill_name_ratio():
    """_ratio helper must return 1.0 for exact match and <0.90 for different names."""
    from backend.tools.backfill_player_stats_fotmob_id import _ratio
    assert _ratio("Cristiano Ronaldo", "Cristiano Ronaldo") == 1.0
    assert _ratio("Ronaldo", "Ronaldo C") < 0.90
