"""Tests for update_shadow_candidate_clv.py (Phase 27)."""
from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

_NOW = datetime(2026, 6, 21, 10, 0, 0, tzinfo=timezone.utc)
_PAST_KO = _NOW - timedelta(hours=3)
# _FUTURE_KO must be relative to wall-clock so it remains in the future regardless
# of when the test runs (avoid hardcoded date going stale after session date).
from datetime import datetime as _dt
_FUTURE_KO = _dt.now(timezone.utc) + timedelta(hours=12)


def _mk_evidence(eid=1, match_id=100, market="1x2", selection="Home",
                  line=None, devig=0.45, raw_odds=2.10,
                  clv=None, closing=None, kickoff=None, excluded=False):
    ev = MagicMock()
    ev.id = eid
    ev.match_id = match_id
    ev.fixture = f"H{match_id} vs A{match_id}"
    ev.candidate_id = "shadow_v2_pit_candidate_v1"
    ev.market = market
    ev.selection = selection
    ev.line = line
    ev.devig_implied_prob = devig
    ev.raw_odds = raw_odds
    ev.clv = clv
    ev.closing_odds = closing
    ev.closing_snapshot_at = None
    ev.closing_devig_implied_prob = None
    ev.clv_status = None
    ev.snapshot_at = None   # Phase 36: must be explicit so snapshot_gap_min stays None
    ev.kickoff_at = (kickoff or _PAST_KO).replace(tzinfo=None)
    ev.excluded_from_metrics = excluded
    ev.updated_at = None
    return ev


_ODDS_H2H = {
    "h2h": {"home": 1.95, "draw": 3.40, "away": 4.00,
             "implied_home": 0.50, "implied_draw": 0.29, "implied_away": 0.25},
}


# ── Test 13: CLV computed correctly ──────────────────────────────────────────

def test_clv_computed_correctly():
    from backend.tools import update_shadow_candidate_clv as mod
    ev = _mk_evidence(eid=1, match_id=200, devig=0.45)
    # closing implied = 0.50 → CLV = 0.50 - 0.45 = +0.05
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.update_shadow_candidate_clv.get_odds_summary",
               return_value=_ODDS_H2H), \
         patch("backend.tools.update_shadow_candidate_clv._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert out["updated"] == 1
    assert ev.clv == pytest_round(0.05)
    assert ev.clv_status == "CLV_POSITIVE_ODDS_MOVED_AWAY"
    assert out["production_write"] is False


def pytest_round(v, d=4):
    return round(v, d)


# ── Test 14: No Prediction writes ─────────────────────────────────────────────

def test_clv_no_prediction_writes():
    import backend.tools.update_shadow_candidate_clv as mod
    src = inspect.getsource(mod)
    for banned in ("Prediction(", "db.add(pred", ".best_bet =",
                   "chat_completion(", "fit_platt("):
        assert banned not in src, f"banned: {banned}"


# ── Test 14b: Missing closing odds ────────────────────────────────────────────

def test_clv_missing_closing_odds():
    from backend.tools import update_shadow_candidate_clv as mod
    ev = _mk_evidence(eid=2, match_id=201, devig=0.45)
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.update_shadow_candidate_clv.get_odds_summary",
               return_value=None), \
         patch("backend.tools.update_shadow_candidate_clv._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert out["missing_closing_odds"] == 1
    assert ev.clv_status == "CLV_MISSING_CLOSING_ODDS"


# ── Test: CLV negative when odds shortened ────────────────────────────────────

def test_clv_negative_odds_moved_towards():
    from backend.tools import update_shadow_candidate_clv as mod
    ev = _mk_evidence(eid=3, match_id=202, devig=0.55)
    # closing implied = 0.50 → CLV = 0.50 - 0.55 = -0.05
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.update_shadow_candidate_clv.get_odds_summary",
               return_value=_ODDS_H2H), \
         patch("backend.tools.update_shadow_candidate_clv._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert out["updated"] == 1
    assert ev.clv_status == "CLV_NEGATIVE_ODDS_MOVED_TOWARDS"


# ── Test: JSON serializable ───────────────────────────────────────────────────

def test_clv_json_serializable():
    from backend.tools import update_shadow_candidate_clv as mod
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    with patch("backend.models.database.SessionLocal", return_value=db):
        out = mod.run()
    parsed = json.loads(json.dumps(out, default=str))
    assert "updated" in parsed


# ── Phase 33: future kickoff + finished match → CLV must update ───────────────

def test_clv_future_kickoff_finished_match():
    """CLV update must run when match.status='finished', even if scheduled
    kickoff_at is still in the future (early finish scraped before wall-clock)."""
    from backend.tools import update_shadow_candidate_clv as mod

    ev = _mk_evidence(eid=10, match_id=300, devig=0.45,
                      kickoff=_FUTURE_KO)  # future scheduled KO

    _finished_match = MagicMock()
    _finished_match.status = "finished"

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = _finished_match

    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.update_shadow_candidate_clv.get_odds_summary",
               return_value=_ODDS_H2H), \
         patch("backend.tools.update_shadow_candidate_clv._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    # Match is finished → should proceed regardless of future kickoff
    assert out["updated"] == 1
    assert ev.clv_status == "CLV_POSITIVE_ODDS_MOVED_AWAY"  # 0.50-0.45=+0.05


def test_clv_future_kickoff_not_started_skipped():
    """CLV must NOT be updated when match is not started AND kickoff is future."""
    from backend.tools import update_shadow_candidate_clv as mod

    ev = _mk_evidence(eid=11, match_id=301, devig=0.45,
                      kickoff=_FUTURE_KO)

    _scheduled_match = MagicMock()
    _scheduled_match.status = "scheduled"

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [ev]
    db.query.return_value.filter.return_value.first.return_value = _scheduled_match

    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.update_shadow_candidate_clv.get_odds_summary",
               return_value=_ODDS_H2H), \
         patch("backend.tools.update_shadow_candidate_clv._aware",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None):
        out = mod.run()
    assert out["updated"] == 0
    assert ev.clv_status is None


# ── Test: llm_guardrail present ───────────────────────────────────────────────

def test_clv_llm_guardrail():
    from backend.tools import update_shadow_candidate_clv as mod
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    with patch("backend.models.database.SessionLocal", return_value=db):
        out = mod.run()
    assert out["llm_guardrail"]["uses_llm"] is False
