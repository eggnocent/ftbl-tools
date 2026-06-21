"""
Tests for Phase 11 — shadow watchlist forward tracking.

Covers freeze tool (freeze_shadow_watchlist_snapshots) + result update shell
(update_shadow_watchlist_results). Uses an isolated in-memory SQLite DB so no
production data is touched.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest


# ── Isolated in-memory DB ──────────────────────────────────────────────────────

@pytest.fixture
def mem_db(monkeypatch):
    """Spin up an isolated in-memory SQLite with the real schema."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import backend.models.database as dbmod

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    dbmod.Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)

    # Tools do `from backend.models.database import SessionLocal, ... init_db`
    # at call time, so patching the module attributes is picked up.
    monkeypatch.setattr(dbmod, "SessionLocal", TestSession)
    monkeypatch.setattr(dbmod, "init_db", lambda: None)

    return TestSession, engine, dbmod


def _seed_match(dbmod, TestSession, match_id=15789, fixture="Uzbekistan vs Colombia",
                kickoff_offset_hours=6, status="scheduled",
                home_score=None, away_score=None):
    from backend.models.database import Match, MatchOdds
    s = TestSession()
    base_now = datetime.now(timezone.utc).replace(tzinfo=None)
    fixtures = [(match_id, fixture, kickoff_offset_hours, status, home_score, away_score)]
    if match_id == 15789:
        fixtures.extend([
            (15796, "Brazil vs Haiti", 6, "scheduled", None, None),
            (15786, "Portugal vs Congo DR", 6, "scheduled", None, None),
        ])
    for mid, fx, offset, st, hs, aw in fixtures:
        ko = base_now + timedelta(hours=offset)
        home, away = fx.split(" vs ")
        m = Match(id=mid, home_team=home, away_team=away, league="FIFA World Cup",
                  match_date=ko, status=st, home_score=hs, away_score=aw)
        s.add(m)
        s.add(MatchOdds(match_id=mid, source="test", bookmaker="1xBet",
                        market="totals", home_odds=1.976, draw_odds=None,
                        away_odds=None, over_under_line=2.5,
                        fetched_at=base_now - timedelta(hours=1)))
    s.commit(); s.close()


# ── Mock watchlist output (what build_shadow_watchlist.run returns) ────────────

def _watchlist_out(grouped=True):
    odds_snapshot_at = (
        datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    ).isoformat()
    primary = {
        "match_id": 15789, "fixture": "Uzbekistan vs Colombia", "league": "FIFA World Cup",
        "market": "UNDER_2_5", "market_type": "TOTALS", "side": "under", "line": 2.5,
        "bookmaker": "1xBet", "raw_odds": 1.976, "quote_bound": True,
        "raw_implied_prob": 0.5061, "devig_implied_prob": 0.4879,
        "model_prob": 0.604, "edge": 0.1161, "score": 0.066618,
        "tier": "ROBUST_WATCHLIST", "trace_version": "v2",
        "prob_engine": "shadow_probability_engine_v2",
        "selector_version": "shadow_market_selector_v2",
        "odds_snapshot_at": odds_snapshot_at,
        "confidence_label": "shadow_uncalibrated_high",
        "warning_banner": ["SHADOW_ONLY", "UNCALIBRATED", "NOT_PRODUCTION",
                           "DO_NOT_PLACE_BET_AUTOMATICALLY"],
        "robustness": {"available": True, "classification": "ROBUST", "pass_rate": 1.0,
                       "min_edge": 0.0941, "median_edge": 0.1161,
                       "warnings": ["VARIANCE_SAMPLE_SMALL_N_LT_30",
                                    "VARIANCE_SOURCE_NOT_POINT_IN_TIME"]},
        "warnings": ["VARIANCE_SAMPLE_SMALL_N_LT_30", "VARIANCE_SOURCE_NOT_POINT_IN_TIME"],
        "production_allowed": False, "used_for_final_prediction": False,
    }
    secondary = {
        **primary, "market": "UNDER_3_5", "line": 3.5, "raw_odds": 1.32,
        "model_prob": 0.783, "edge": 0.0681, "score": 0.0507,
    }
    if grouped:
        primary["thesis_id"] = "LOW_TOTALS_THESIS"
        primary["thesis_role"] = "primary"
        primary["correlated_with"] = ["UNDER_3_5", "BTTS_NO"]
        primary["exposure_independent"] = False
        secondary["thesis_id"] = "LOW_TOTALS_THESIS"
        secondary["thesis_role"] = "correlated_secondary"
        secondary["primary_market"] = "UNDER_2_5"
        secondary["exposure_independent"] = False
    return {
        "candidates": [primary, secondary],
        "per_match": [
            {"match_id": 15789, "fixture": "Uzbekistan vs Colombia",
             "headline_tier": "ROBUST_WATCHLIST", "eligible_count": 2},
            {"match_id": 15796, "fixture": "Brazil vs Haiti",
             "headline_tier": "NO_EDGE", "eligible_count": 0},
            {"match_id": 15786, "fixture": "Portugal vs Congo DR",
             "headline_tier": "NOT_EXECUTABLE", "eligible_count": 0},
        ],
        "summary": {},
    }


# ── 1. Robust primary candidate can be frozen ─────────────────────────────────

def test_robust_primary_frozen(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        out = fz.run(match_ids=[15789, 15796, 15786],
                     prob_engine="shadow_v2", selector="shadow_v2")
    assert out["summary"]["frozen_forward"] == 1  # pre-kickoff → FORWARD
    fr = out["frozen_snapshots"]
    assert len(fr) == 1
    assert fr[0]["market"] == "UNDER_2_5"
    assert fr[0]["thesis_role"] == "primary"
    assert fr[0]["snapshot_mode"] == "FORWARD"
    assert fr[0]["excluded_from_metrics"] is False


# ── 2. Secondary correlated NOT frozen as independent exposure ─────────────────

def test_secondary_not_frozen(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        out = fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
    frozen_markets = {f["market"] for f in out["frozen_snapshots"]}
    assert "UNDER_3_5" not in frozen_markets  # secondary excluded
    assert out["summary"]["frozen_forward"] == 1


# ── 3 & 4. NO_EDGE / NOT_EXECUTABLE matches skipped ───────────────────────────

def test_no_edge_and_not_executable_skipped(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        out = fz.run(match_ids=[15789, 15796, 15786],
                     prob_engine="shadow_v2", selector="shadow_v2")
    assert out["summary"]["skipped_no_edge"] == 1
    assert out["summary"]["skipped_not_executable"] == 1


# ── 5. POST_KICKOFF blocked ────────────────────────────────────────────────────

def test_post_kickoff_blocked(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession, kickoff_offset_hours=-3)  # already kicked off
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        out = fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
    assert out["summary"]["frozen_forward"] == 0
    assert out["summary"]["frozen_retrospective_debug"] == 0
    assert out["summary"]["skipped_post_kickoff"] == 1


def test_post_kickoff_allowed_creates_retrospective_debug(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession, kickoff_offset_hours=-3)
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        out = fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2",
                     allow_post_kickoff=True)
    # Phase 11.5: post-kickoff freeze is RETROSPECTIVE_DEBUG, excluded from metrics
    assert out["summary"]["frozen_forward"] == 0
    assert out["summary"]["frozen_retrospective_debug"] == 1
    assert out["summary"]["excluded_from_metrics"] == 1
    r = out["frozen_snapshots"][0]
    assert r["snapshot_mode"] == "RETROSPECTIVE_DEBUG"
    assert r["is_retrospective_debug"] is True
    assert r["excluded_from_metrics"] is True
    assert r["exclusion_reason"] == "POST_KICKOFF_DEBUG_FREEZE"
    assert r["is_pre_kickoff"] is False
    assert "RETROSPECTIVE_DEBUG_NOT_FORWARD_SAMPLE" in r["warnings"]
    # PIT provenance block present
    pp = r["pit_provenance"]
    assert pp["snapshot_mode"] == "RETROSPECTIVE_DEBUG"
    assert pp["excluded_from_metrics"] is True
    assert pp["is_pre_kickoff"] is False


def test_forward_snapshot_has_pit_provenance(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession)  # pre-kickoff
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        out = fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
    r = out["frozen_snapshots"][0]
    assert r["snapshot_mode"] == "FORWARD"
    pp = r["pit_provenance"]
    assert pp["snapshot_mode"] == "FORWARD"
    assert pp["is_pre_kickoff"] is True
    assert pp["excluded_from_metrics"] is False
    assert "frozen_at" in pp and "kickoff_at" in pp and "odds_snapshot_at" in pp
    # Source-not-PIT warning retained
    assert "VARIANCE_SOURCE_NOT_POINT_IN_TIME" in pp["warnings"]


# ── 6. Duplicate snapshot prevented ────────────────────────────────────────────

def test_duplicate_prevented(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
        out2 = fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
    assert out2["summary"]["frozen_forward"] == 0
    assert out2["summary"]["duplicates"] == 1


# ── 7-12. Frozen snapshot content + guardrails ────────────────────────────────

def test_frozen_snapshot_fields_and_guardrails(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        out = fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
    r = out["frozen_snapshots"][0]
    assert r["raw_odds"] == 1.976                       # 7
    assert r["odds_snapshot_at"] is not None               # 8
    assert r["thesis_id"] == "LOW_TOTALS_THESIS"        # 9
    assert "SHADOW_ONLY" in r["warning_banner"]         # 10
    assert "NOT_PRODUCTION" in r["warning_banner"]      # 10
    assert r["used_for_final_prediction"] is False      # 11
    assert r["production_allowed"] is False             # 12

    # Persisted row reflects the same
    from backend.models.database import GraphShadowWatchlistSnapshot
    s = TestSession()
    row = s.query(GraphShadowWatchlistSnapshot).filter_by(match_id=15789).first()
    assert row.used_for_final_prediction is False
    assert row.production_allowed is False
    assert row.result_status == "pending"
    s.close()


# ── 13 & 14. No Prediction / Match.best_bet writes ────────────────────────────

def test_no_prediction_or_best_bet_writes(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
    from backend.models.database import Prediction, Match
    s = TestSession()
    assert s.query(Prediction).count() == 0
    m = s.query(Match).filter_by(id=15789).first()
    assert m.best_bet is None
    s.close()


# ── 15 & 16. No LLM / no market_service in source ─────────────────────────────

def test_no_llm_no_market_service_in_source():
    import inspect
    import backend.tools.freeze_shadow_watchlist_snapshots as fz
    import backend.tools.update_shadow_watchlist_results as up
    for mod in (fz, up):
        src = inspect.getsource(mod)
        for banned in ("openai", "ollama", "llm_service", "chat_completion",
                       "_python_select_markets", "market_service", ".best_bet ="):
            assert banned not in src, f"{mod.__name__}: banned ref {banned!r}"


# ── 17. Output JSON serializable ───────────────────────────────────────────────

def test_freeze_output_json_serializable(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession)
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        out = fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
    json.loads(json.dumps(out, default=str))


# ── 18. Update result shell handles pending safely ────────────────────────────

def test_update_results_pending_when_no_score(mem_db):
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession)  # scheduled, no score
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    from backend.tools import update_shadow_watchlist_results as up
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
    out = up.run()
    assert out["summary"]["evaluated"] == 0
    assert out["summary"]["still_pending"] == 1


def test_update_results_evaluates_forward_after_finish(mem_db):
    """Realistic forward flow: freeze pre-kickoff (FORWARD), match finishes, evaluate."""
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession, kickoff_offset_hours=6)  # pre-kickoff
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    from backend.tools import update_shadow_watchlist_results as up
    from backend.models.database import Match
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2")
    # Match finishes 1-0 → total 1 → UNDER_2_5 hits
    s = TestSession()
    m = s.query(Match).filter_by(id=15789).first()
    m.status = "finished"; m.home_score = 1; m.away_score = 0
    s.commit(); s.close()

    out = up.run()
    assert out["summary"]["evaluated"] == 1
    ev = out["evaluated"][0]
    assert ev["market"] == "UNDER_2_5"
    assert ev["market_hit"] is True
    assert ev["profit_units_1u"] == round(1.976 - 1.0, 4)
    assert ev["result_status"] == "evaluated"
    assert ev["used_for_final_prediction"] is False


def test_update_results_skips_retrospective_debug_by_default(mem_db):
    """RETROSPECTIVE_DEBUG snapshots are excluded from metrics by default."""
    TestSession, engine, dbmod = mem_db
    # Finished match, frozen with allow_post_kickoff → RETROSPECTIVE_DEBUG
    _seed_match(dbmod, TestSession, kickoff_offset_hours=-5,
                status="finished", home_score=1, away_score=0)
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    from backend.tools import update_shadow_watchlist_results as up
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2",
               allow_post_kickoff=True)
    # Default: skip retrospective debug
    out = up.run()
    assert out["summary"]["evaluated"] == 0
    assert out["summary"]["skipped_retrospective_debug"] == 1
    assert out["skipped_retrospective_debug"][0]["reason"] == \
        "SKIPPED_RETROSPECTIVE_DEBUG_EXCLUDED_FROM_METRICS"


def test_update_results_includes_retrospective_debug_with_flag(mem_db):
    """Only with explicit flag are RETROSPECTIVE_DEBUG rows evaluated."""
    TestSession, engine, dbmod = mem_db
    _seed_match(dbmod, TestSession, kickoff_offset_hours=-5,
                status="finished", home_score=1, away_score=0)
    from backend.tools import freeze_shadow_watchlist_snapshots as fz
    from backend.tools import update_shadow_watchlist_results as up
    with patch("backend.tools.build_shadow_watchlist.run", return_value=_watchlist_out()):
        fz.run(match_ids=[15789], prob_engine="shadow_v2", selector="shadow_v2",
               allow_post_kickoff=True)
    out = up.run(include_retrospective_debug=True)
    assert out["summary"]["evaluated"] == 1
    assert out["evaluated"][0]["market_hit"] is True
