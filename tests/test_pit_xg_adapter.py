"""
Tests for pit_xg_adapter.py (Phase 17).

Real in-memory SQLite so the as-of (cutoff) xG filtering is genuinely exercised.
"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchStatistics
from backend.core.prediction.pit_xg_adapter import (
    build_synthetic_xg_asof, MATCH_LEVEL_XG_PRIOR_ONLY, NO_XG_SOURCE_AVAILABLE)

_CUTOFF = datetime(2026, 6, 18, 9, 0, 0)


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _add(db, mid, home, away, date, hxg=None, axg=None):
    db.add(Match(id=mid, home_team=home, away_team=away, match_date=date,
                 home_score=1, away_score=0, league="FIFA World Cup", status="finished"))
    if hxg is not None or axg is not None:
        db.add(MatchStatistics(match_id=mid, home_xg=hxg, away_xg=axg))


def _seed(db, n_before=8):
    for i in range(n_before):
        _add(db, 100 + i, "A", f"Opp{i}", datetime(2026, 1, 1 + i), hxg=1.4, axg=0.9)
    # Target match (at cutoff) with a wild xG — must be excluded.
    _add(db, 999, "A", "Target", _CUTOFF, hxg=9.0, axg=9.0)
    # Future match — must be excluded.
    _add(db, 1000, "A", "Future", datetime(2026, 7, 1), hxg=8.0, axg=8.0)
    db.commit()


# ── 1. Prior xG only uses matches before cutoff ───────────────────────────────

def test_only_before_cutoff():
    db = _db(); _seed(db)
    out = build_synthetic_xg_asof(db, "A", _CUTOFF, match_id=999, min_matches=5)
    assert out["xg_available"] is True
    assert out["n_matches"] == 8
    assert out["xg_for_mean"] == 1.4
    assert out["xg_against_mean"] == 0.9
    assert out["source"] == MATCH_LEVEL_XG_PRIOR_ONLY


# ── 2. Target match excluded ──────────────────────────────────────────────────

def test_target_excluded():
    db = _db(); _seed(db)
    out = build_synthetic_xg_asof(db, "A", _CUTOFF, match_id=999, min_matches=5)
    # The 9.0 target xG would blow up the mean if leaked.
    assert out["xg_for_mean"] == 1.4


# ── 3. Season aggregate without cutoff rejected (no match-level xG → no source) ─

def test_no_match_level_xg_rejected():
    db = _db()
    # Matches exist but NONE carry match-level xG (only season aggregate would).
    for i in range(8):
        _add(db, 200 + i, "B", f"Z{i}", datetime(2026, 1, 1 + i))  # no stats
    db.commit()
    out = build_synthetic_xg_asof(db, "B", _CUTOFF, min_matches=5)
    assert out["xg_available"] is False
    assert out["source"] == NO_XG_SOURCE_AVAILABLE
    assert out["fallback_reason"] == "NO_PRIOR_XG_HISTORY_BEFORE_CUTOFF"


# ── 4. No prior xG = SAFE_UNAVAILABLE, not fake ───────────────────────────────

def test_no_prior_xg_safe_unavailable():
    db = _db()
    out = build_synthetic_xg_asof(db, "Nobody", _CUTOFF, min_matches=5)
    assert out["pit_safe"] is True
    assert out["xg_available"] is False
    assert "xg_for_mean" not in out  # no fabricated value


def test_insufficient_prior_xg():
    db = _db()
    for i in range(3):  # 3 < 5
        _add(db, 300 + i, "C", f"W{i}", datetime(2026, 1, 1 + i), hxg=1.2, axg=1.0)
    db.commit()
    out = build_synthetic_xg_asof(db, "C", _CUTOFF, min_matches=5)
    assert out["xg_available"] is False
    assert out["fallback_reason"] == "INSUFFICIENT_PRIOR_XG_BEFORE_CUTOFF"


# ── 5. Missing cutoff returns blocked ─────────────────────────────────────────

def test_missing_cutoff_blocked():
    db = _db(); _seed(db)
    out = build_synthetic_xg_asof(db, "A", None, match_id=999)
    assert out["blocked"] is True
    assert out["fallback_reason"] == "CUTOFF_AT_MISSING"


# ── 6. Output JSON serializable ───────────────────────────────────────────────

def test_json_serializable():
    db = _db(); _seed(db)
    out = build_synthetic_xg_asof(db, "A", _CUTOFF, match_id=999, min_matches=5)
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["source"] == MATCH_LEVEL_XG_PRIOR_ONLY


# ── Guardrail: no DB writes / no LLM ──────────────────────────────────────────

def test_no_db_writes_or_llm():
    import inspect
    import backend.core.prediction.pit_xg_adapter as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src and "db.commit(" not in src
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat"):
        assert banned not in src
