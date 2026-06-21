"""
Tests for pit_team_stats.py (Phase 16).

Uses a real in-memory SQLite DB so the as-of (cutoff) filtering is genuinely
exercised, not mocked away.
"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.core.prediction.pit_team_stats import (
    build_team_stats_asof, build_team_variance_asof)

_CUTOFF = datetime(2026, 6, 18, 9, 0, 0)


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _add(db, mid, home, away, date, hs, as_, league="FIFA World Cup"):
    db.add(Match(id=mid, home_team=home, away_team=away, match_date=date,
                 home_score=hs, away_score=as_, league=league, status="finished"))


def _seed(db, n_before=12):
    # n prior matches for team "A" before cutoff, plus 1 target + 1 after.
    for i in range(n_before):
        _add(db, 100 + i, "A", f"Opp{i}", datetime(2026, 1, 1 + i), 2, 0)
    # Target match (at cutoff) — must be excluded.
    _add(db, 999, "A", "Target", _CUTOFF, 5, 5)
    # Future match (after cutoff) — must be excluded.
    _add(db, 1000, "A", "Future", datetime(2026, 7, 1), 9, 9)
    db.commit()


# ── 1. As-of stats only use matches before cutoff ─────────────────────────────

def test_only_before_cutoff():
    db = _db(); _seed(db)
    out = build_team_stats_asof(db, "A", _CUTOFF, match_id=999, min_matches=5)
    assert out["available"] is True
    assert out["n_matches"] == 12          # excludes target + future
    assert out["goals_for_mean"] == 2.0    # all prior = 2-0 wins
    assert out["goals_against_mean"] == 0.0


# ── 2. Target match excluded ──────────────────────────────────────────────────

def test_target_match_excluded():
    db = _db(); _seed(db)
    out = build_team_stats_asof(db, "A", _CUTOFF, match_id=999, min_matches=5)
    # If the 5-5 target leaked in, the mean would not be a clean 2.0.
    assert out["goals_for_mean"] == 2.0
    assert out["goals_against_mean"] == 0.0


# ── 3. Missing cutoff returns blocked reason ──────────────────────────────────

def test_missing_cutoff():
    db = _db(); _seed(db)
    out = build_team_stats_asof(db, "A", None, match_id=999)
    assert out["available"] is False
    assert out["reason"] == "CUTOFF_AT_MISSING"


# ── 4. Insufficient prior matches returns explicit reason ─────────────────────

def test_insufficient_prior():
    db = _db()
    _add(db, 1, "B", "X", datetime(2026, 1, 1), 1, 0); db.commit()
    out = build_team_stats_asof(db, "B", _CUTOFF, min_matches=5)
    assert out["available"] is False
    assert out["reason"] == "INSUFFICIENT_PRIOR_MATCHES"
    assert out["n_matches"] == 1


def test_no_prior_history():
    db = _db()
    out = build_team_stats_asof(db, "Nobody", _CUTOFF, min_matches=5)
    assert out["available"] is False
    assert out["reason"] == "NO_PRIOR_MATCH_HISTORY"


# ── 5. Variance with n<10 = safe but unavailable (not unsafe) ─────────────────

def test_variance_safe_unavailable():
    db = _db()
    for i in range(6):  # only 6 < 10
        _add(db, 200 + i, "C", f"Z{i}", datetime(2026, 1, 1 + i), 1, 1)
    db.commit()
    out = build_team_variance_asof(db, "C", _CUTOFF, min_matches=10)
    assert out["pit_safe"] is True
    assert out["variance_available"] is False
    assert out["fallback_reason"] == "INSUFFICIENT_PRIOR_MATCHES_FOR_VARIANCE"


def test_variance_available_when_enough():
    db = _db()
    for i in range(12):
        _add(db, 300 + i, "D", f"W{i}", datetime(2026, 1, 1 + i), i % 3, 1)
    db.commit()
    out = build_team_variance_asof(db, "D", _CUTOFF, min_matches=10)
    assert out["variance_available"] is True
    assert out["goals_for_var"] is not None


# ── 6. Output JSON serializable ───────────────────────────────────────────────

def test_json_serializable():
    db = _db(); _seed(db)
    out = build_team_stats_asof(db, "A", _CUTOFF, match_id=999, min_matches=5)
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["source"] == "match_results_before_cutoff"
