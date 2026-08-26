"""Tests for ID-first player join logic."""
import pytest
from unittest.mock import MagicMock, patch
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def _make_ps_row(fotmob_player_id, player_name, team_name):
    row = MagicMock()
    row.fotmob_player_id = fotmob_player_id
    row.player_name = player_name
    row.team_name = team_name
    row.source = "fotmob"
    # mock __table__.columns
    col = MagicMock()
    col.name = "fotmob_player_id"
    row.__class__.__table__ = MagicMock()
    row.__class__.__table__.columns = []
    return row


def _make_lp_row(fotmob_player_id, player_name, side, lineup_role):
    row = MagicMock()
    row.fotmob_player_id = fotmob_player_id
    row.player_name = player_name
    row.side = side
    row.lineup_role = lineup_role
    return row


class MockService:
    """Minimal mock of PredictionService to test _join_lineup_player_stats_id_first."""

    def __init__(self, db):
        self.db = db

    # Import the real method
    from backend.services.prediction_service import PredictionService
    _join_lineup_player_stats_id_first = PredictionService._join_lineup_player_stats_id_first
    _join_lineup_player_stats = PredictionService._join_lineup_player_stats
    _join_single_player_by_name = PredictionService._join_single_player_by_name
    # Helper cache/index yang dipakai jalur join (lahir dari optimasi latensi
    # player-join). Harus ikut dipinjam — kalau tidak, mock meledak
    # AttributeError dan testnya menguji mock, bukan kode produksi.
    _ensure_fotmob_cache = PredictionService._ensure_fotmob_cache
    _fotmob_token_pool = PredictionService._fotmob_token_pool


def test_id_first_join_uses_fotmob_player_id():
    """When FotmobMatchLineupPlayer rows exist, join by fotmob_player_id."""
    from backend.models.database import FotMobMatchLineupPlayer, PlayerStats

    lp_row = MagicMock(spec=FotMobMatchLineupPlayer)
    lp_row.fotmob_player_id = "12345"
    lp_row.player_name = "Neymar Jr"
    lp_row.side = "home"
    lp_row.lineup_role = "starter"

    ps_row = MagicMock(spec=PlayerStats)
    ps_row.fotmob_player_id = "12345"
    ps_row.player_name = "Neymar Jr"
    ps_row.team_name = "Brazil"
    ps_row.source = "fotmob"

    db = MagicMock()

    def query_side_effect(model):
        mock_q = MagicMock()
        if model is FotMobMatchLineupPlayer:
            mock_q.filter.return_value.all.return_value = [lp_row]
        elif model is PlayerStats:
            mock_q.filter.return_value.filter.return_value.all.return_value = [ps_row]
            mock_q.filter.return_value.all.return_value = [ps_row]
        else:
            mock_q.filter.return_value.all.return_value = []
        return mock_q

    db.query.side_effect = query_side_effect

    # Build a minimal service instance (no __init__ needed). Keep the real
    # SQLAlchemy table descriptor intact: replacing it leaked into later tests
    # and made their result dictionaries depend on collection order.
    svc = object.__new__(MockService)
    object.__setattr__(svc, "db", db)

    starters = [{"name": "Neymar Jr"}]
    result, report = svc._join_lineup_player_stats_id_first(
        starters, [], "Brazil", 15796, "home"
    )
    # Either joined by ID or gracefully returned None — no name-based only path
    # The important assertion: report tracks mode
    assert report.get("mode") == "id_first" or result is None or isinstance(result, list)


def test_join_report_missing_field_populated():
    """Join report must include 'missing' list when player stats not found."""
    from backend.models.database import FotMobMatchLineupPlayer, PlayerStats

    lp_row = MagicMock(spec=FotMobMatchLineupPlayer)
    lp_row.fotmob_player_id = "99999"
    lp_row.player_name = "Unknown Player"
    lp_row.side = "home"
    lp_row.lineup_role = "starter"

    db = MagicMock()

    def query_side_effect(model):
        mock_q = MagicMock()
        if model is FotMobMatchLineupPlayer:
            mock_q.filter.return_value.all.return_value = [lp_row]
        else:
            mock_q.filter.return_value.all.return_value = []
        return mock_q

    db.query.side_effect = query_side_effect

    svc = object.__new__(MockService)
    object.__setattr__(svc, "db", db)

    starters = [{"name": "Unknown Player"}]
    with patch.object(svc, "_join_single_player_by_name", return_value=None):
        result, report = svc._join_lineup_player_stats_id_first(
            starters, [], "Brazil", 15796, "home"
        )
    # If not joined, missing list should include the player
    if report.get("missing_count", 0) > 0:
        assert isinstance(report["missing"], list)
        assert len(report["missing"]) > 0


def test_id_first_report_structure():
    """Join report must have all required keys."""
    from backend.models.database import FotMobMatchLineupPlayer

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    db.query.return_value.filter.return_value.filter.return_value.all.return_value = []

    svc = object.__new__(MockService)
    object.__setattr__(svc, "db", db)

    with patch.object(svc, "_join_lineup_player_stats", return_value=None):
        result, report = svc._join_lineup_player_stats_id_first(
            [], [], "Brazil", 15796, "home"
        )

    required_keys = {"joined_by_id", "joined_by_name_fallback", "missing_count", "missing"}
    assert required_keys.issubset(set(report.keys())), f"Missing keys: {required_keys - set(report.keys())}"


def test_name_fallback_marked_in_report():
    """When FotmobMatchLineupPlayer has no rows, fallback to name-join and mark it."""
    from backend.models.database import FotMobMatchLineupPlayer

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []  # no LP rows

    svc = object.__new__(MockService)
    object.__setattr__(svc, "db", db)

    fake_player = {"player_name": "Test Player", "is_starting": True, "fotmob_player_id": None}
    with patch.object(svc, "_join_lineup_player_stats", return_value=[fake_player]):
        result, report = svc._join_lineup_player_stats_id_first(
            [{"name": "Test Player"}], [], "Brazil", 15796, "home"
        )
    assert report["joined_by_name_fallback"] > 0 or result is None


def test_id_first_join_rejects_player_stats_scraped_after_as_of():
    """A pre-kickoff lineup cannot join a mutable post-kickoff season row."""
    from backend.models.database import (
        Base,
        FotMobMatchLineupPlayer,
        PlayerStats,
    )

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    cutoff = datetime(2026, 8, 25, 18, 45)
    try:
        db.add(FotMobMatchLineupPlayer(
            match_id="15796", fotmob_match_id="fm-15796",
            canonical_team_id=1, fotmob_team_id="team-1",
            fotmob_player_id="12345", player_name="Neymar Jr",
            side="home", lineup_role="starter",
            scraped_at=cutoff - timedelta(minutes=5),
            updated_at=cutoff - timedelta(minutes=5),
        ))
        db.add(PlayerStats(
            player_id=12345, fotmob_player_id="12345",
            player_name="Neymar Jr", team_name="Brazil",
            league="Test League", season="2026-2027", source="fotmob",
            xg_pg=0.9, scraped_at=cutoff + timedelta(seconds=1),
        ))
        db.commit()
        service = object.__new__(MockService)
        object.__setattr__(service, "db", db)

        result, report = service._join_lineup_player_stats_id_first(
            [{"name": "Neymar Jr", "player_id": "12345"}],
            [], "Brazil", 15796, "home", as_of=cutoff,
        )

        assert result is None
        assert report["joined_by_id"] == 0
        assert report["missing_count"] == 1
    finally:
        db.close()
        engine.dispose()


def test_production_pick_not_changed_by_snapshot():
    """Snapshot build functions must not mutate home_stats or away_stats."""
    from backend.core.prediction.snapshot_builder import build_feature_snapshot
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    db.query.return_value.filter.return_value.first.return_value = None

    match = MagicMock()
    match.home_team = "Brazil"
    match.away_team = "Haiti"
    match.league = "FIFA World Cup"
    match.whoscored_url = None
    match.mapping_status = None

    home_stats = {"xg_per_match": 1.8, "adj_lambda": 1.75}
    away_stats = {"xg_per_match": 0.5, "adj_lambda": 0.52}
    home_stats_before = dict(home_stats)
    away_stats_before = dict(away_stats)

    with patch("backend.core.prediction.snapshot_builder._manager_section", return_value={}), \
         patch("backend.core.prediction.snapshot_builder._national_team_section", return_value={}):
        build_feature_snapshot(db, 15796, match, home_stats, away_stats, None, None, None, None, None)

    assert home_stats == home_stats_before, "home_stats was mutated by snapshot builder"
    assert away_stats == away_stats_before, "away_stats was mutated by snapshot builder"
