"""Tests for settle_shadow_candidate_evidence.py (Phase 27)."""
from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

_NOW = datetime(2026, 6, 21, 10, 0, 0, tzinfo=timezone.utc)
_PAST_KO = _NOW - timedelta(hours=5)
# _FUTURE_KO must be relative to wall-clock so the test remains valid after
# the session date passes (hardcoded future dates go stale).
from datetime import datetime as _dt
_FUTURE_KO = _dt.now(timezone.utc) + timedelta(hours=12)


def _mk_ev(eid=1, match_id=300, market="1x2", selection="Home",
            line=None, settlement_status="pending"):
    ev = MagicMock()
    ev.id = eid
    ev.match_id = match_id
    ev.fixture = f"H{match_id} vs A{match_id}"
    ev.candidate_id = "shadow_v2_pit_candidate_v1"
    ev.market = market
    ev.selection = selection
    ev.line = line
    ev.kickoff_at = _PAST_KO.replace(tzinfo=None)
    ev.settlement_status = settlement_status
    ev.actual_result = None
    ev.market_result = None
    ev.updated_at = None
    return ev


def _mk_match(home_score=2, away_score=1, status="finished"):
    m = MagicMock()
    m.home_score = home_score
    m.away_score = away_score
    m.status = status
    return m


# ── Test 15: WIN/LOSS/PUSH correctly computed ─────────────────────────────────

def test_settlement_1x2_win():
    from backend.tools import settle_shadow_candidate_evidence as mod
    ev = _mk_ev(market="1x2", selection="Home")
    match = _mk_match(home_score=2, away_score=0)
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = match
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.settle_shadow_candidate_evidence._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert out["settled"] == 1
    assert ev.market_result == "WIN"
    assert ev.settlement_status == "settled"
    assert out["production_write"] is False


def test_settlement_1x2_loss():
    from backend.tools import settle_shadow_candidate_evidence as mod
    ev = _mk_ev(market="1x2", selection="Home")
    match = _mk_match(home_score=0, away_score=2)
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = match
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.settle_shadow_candidate_evidence._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert ev.market_result == "LOSS"


def test_settlement_ou_under_win():
    from backend.tools import settle_shadow_candidate_evidence as mod
    ev = _mk_ev(market="over_under", selection="Under 2.5", line=2.5)
    match = _mk_match(home_score=1, away_score=1)
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = match
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.settle_shadow_candidate_evidence._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert ev.market_result == "WIN"


def test_settlement_ou_over_win():
    from backend.tools import settle_shadow_candidate_evidence as mod
    ev = _mk_ev(market="over_under", selection="Over 2.5", line=2.5)
    match = _mk_match(home_score=2, away_score=2)
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = match
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.settle_shadow_candidate_evidence._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert ev.market_result == "WIN"


def test_settlement_btts_yes_win():
    from backend.tools import settle_shadow_candidate_evidence as mod
    ev = _mk_ev(market="btts", selection="Yes")
    match = _mk_match(home_score=1, away_score=1)
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = match
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.settle_shadow_candidate_evidence._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert ev.market_result == "WIN"


def test_settlement_btts_no_win():
    from backend.tools import settle_shadow_candidate_evidence as mod
    ev = _mk_ev(market="btts", selection="No")
    match = _mk_match(home_score=1, away_score=0)
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = match
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.settle_shadow_candidate_evidence._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert ev.market_result == "WIN"


def test_settlement_no_score_void():
    from backend.tools import settle_shadow_candidate_evidence as mod
    ev = _mk_ev(market="1x2", selection="Home")
    match = _mk_match(home_score=None, away_score=None, status="finished")
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = match
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.settle_shadow_candidate_evidence._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert out["no_score_available"] == 1


# ── No Prediction writes ───────────────────────────────────────────────────────

def test_settlement_no_prediction_writes():
    import backend.tools.settle_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    for banned in ("Prediction(", "db.add(pred", ".best_bet ="):
        assert banned not in src, f"banned: {banned}"


# ── JSON serializable ─────────────────────────────────────────────────────────

def test_settlement_json_serializable():
    from backend.tools import settle_shadow_candidate_evidence as mod
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    with patch("backend.models.database.SessionLocal", return_value=db):
        out = mod.run()
    parsed = json.loads(json.dumps(out, default=str))
    assert "settled" in parsed


# ── LLM guardrail ─────────────────────────────────────────────────────────────

def test_settlement_llm_guardrail():
    from backend.tools import settle_shadow_candidate_evidence as mod
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    with patch("backend.models.database.SessionLocal", return_value=db):
        out = mod.run()
    assert out["llm_guardrail"]["uses_llm"] is False
    assert out["production_write"] is False


# ── Phase 33: future kickoff but match finished → settle ─────────────────────

def test_settlement_future_kickoff_finished_match():
    """Primary guard is match.status, not kickoff_at. A match that was finished
    early (score scraped before wall-clock reaches scheduled KO) must still
    be settled — do NOT gate on kickoff_at > now."""
    from backend.tools import settle_shadow_candidate_evidence as mod
    ev = _mk_ev(market="over_under", selection="Under 2.5", line=2.5)
    ev.kickoff_at = _FUTURE_KO.replace(tzinfo=None)  # KO in the future!
    match = _mk_match(home_score=1, away_score=0, status="finished")
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = match
    with patch("backend.models.database.SessionLocal", return_value=db):
        out = mod.run()
    assert out["settled"] == 1
    assert ev.market_result == "WIN"  # 1+0=1 < 2.5 → WIN


def test_settlement_future_kickoff_not_finished_skipped():
    """Match with future KO and status != 'finished' must NOT be settled."""
    from backend.tools import settle_shadow_candidate_evidence as mod
    ev = _mk_ev(market="1x2", selection="Home")
    ev.kickoff_at = _FUTURE_KO.replace(tzinfo=None)
    match = _mk_match(home_score=None, away_score=None, status="scheduled")
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = match
    with patch("backend.models.database.SessionLocal", return_value=db):
        out = mod.run()
    assert out["settled"] == 0
    assert ev.market_result is None


# ── Outcome counts present ────────────────────────────────────────────────────

def test_settlement_outcome_counts_present():
    from backend.tools import settle_shadow_candidate_evidence as mod
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    with patch("backend.models.database.SessionLocal", return_value=db):
        out = mod.run()
    assert "outcome_counts" in out
