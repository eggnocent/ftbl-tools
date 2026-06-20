"""
Phase 5 — Historical shadow backtest leakage guard tests.

Leakage rules (verbatim):
  1. Odds snapshot MUST be before kickoff (fetched_at <= match.match_date)
  2. Lineup snapshot MUST be before kickoff or explicitly marked post_kickoff_blocked
  3. Match result (home_score/away_score) MUST NOT be used in feature computation
  4. odds_at_close is for CLV eval ONLY, never a feature
  5. WhoScored post-match stats MUST NOT enter prematch features (season/team aggregate only)
  6. Player match-event stats from the SAME match after kickoff MUST NOT enter prediction
  7. manager/FIFA/team stats MUST have timestamp valid or marked unknown
"""
from __future__ import annotations

import inspect
import json
import pytest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch


# ── 1. Odds pre-kickoff check helper ──────────────────────────────────────────

def test_odds_pre_kickoff_check_accepts_prematch():
    from backend.tools.build_historical_shadow_backtest_set import _odds_pre_kickoff
    kickoff = datetime(2026, 6, 20, 19, 0, 0, tzinfo=timezone.utc)
    odds = {"fetched_at": "2026-06-20T15:00:00+00:00"}
    ok, reason = _odds_pre_kickoff(odds, kickoff)
    assert ok is True
    assert reason is None


def test_odds_pre_kickoff_check_rejects_postmatch():
    from backend.tools.build_historical_shadow_backtest_set import _odds_pre_kickoff
    kickoff = datetime(2026, 6, 20, 15, 0, 0, tzinfo=timezone.utc)
    odds = {"fetched_at": "2026-06-20T17:00:00+00:00"}  # After kickoff
    ok, reason = _odds_pre_kickoff(odds, kickoff)
    assert ok is False
    assert reason == "ODDS_FETCHED_AFTER_KICKOFF"


def test_odds_pre_kickoff_missing_timestamp_allowed():
    from backend.tools.build_historical_shadow_backtest_set import _odds_pre_kickoff
    kickoff = datetime(2026, 6, 20, 19, 0, 0, tzinfo=timezone.utc)
    odds = {}  # No timestamp
    ok, reason = _odds_pre_kickoff(odds, kickoff)
    assert ok is True  # Allow but flag
    assert reason == "ODDS_NO_TIMESTAMP"


def test_odds_pre_kickoff_no_odds_allowed():
    from backend.tools.build_historical_shadow_backtest_set import _odds_pre_kickoff
    ok, reason = _odds_pre_kickoff(None, datetime(2026, 6, 20, tzinfo=timezone.utc))
    assert ok is True  # No odds → no leakage concern


# ── 2. Post-kickoff skip ───────────────────────────────────────────────────────

def test_build_record_skips_post_kickoff_odds():
    """If odds are fetched AFTER kickoff, record must be skipped with POST_KICKOFF_BLOCKED."""
    from backend.tools.build_historical_shadow_backtest_set import build_match_record

    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.id = 99999
    mock_match.home_team = "A"
    mock_match.away_team = "B"
    mock_match.league = "Premier League"
    mock_match.match_date = datetime(2026, 6, 20, 14, 0, 0, tzinfo=timezone.utc)
    mock_match.home_score = 2
    mock_match.away_score = 1
    mock_match.status = "finished"

    # Odds fetched AFTER kickoff
    with patch("backend.tools.build_historical_shadow_backtest_set._get_1xbet_h2h",
               return_value={
                   "implied_home": 0.55, "implied_draw": 0.24, "implied_away": 0.21,
                   "home": 1.8, "draw": 4.1, "away": 4.7,
                   "fetched_at": "2026-06-20T16:00:00+00:00",  # 2h after KO
                   "bookmaker": "1xBet",
               }):
        rec = build_match_record(mock_db, mock_match, require_odds=True)

    assert rec["skip_reason"] == "POST_KICKOFF_BLOCKED"
    assert rec["eligible"] is False
    assert "ODDS_FETCHED_AFTER_KICKOFF" in rec["leakage_flags"]


# ── 3. Result not used in feature computation ────────────────────────────────

def test_builder_source_does_not_import_result_for_features():
    """home_score/away_score must not flow into lambda computation path."""
    import backend.tools.build_historical_shadow_backtest_set as builder_mod
    src = inspect.getsource(builder_mod)

    # The only allowed uses of home_score/away_score are:
    #   1. Validating scores are available
    #   2. Computing result_key for output
    # They must NOT appear in stat-loading or lambda-computation calls

    # Check that compute_legacy_lambda and _enrich_stats_for_match
    # are not called with score arguments
    lines = src.splitlines()
    compute_call_lines = [
        l for l in lines
        if "compute_legacy_lambda" in l or "_enrich_stats_for_match" in l
    ]
    for line in compute_call_lines:
        assert "home_score" not in line, f"home_score in compute call: {line}"
        assert "away_score" not in line, f"away_score in compute call: {line}"


# ── 4. odds_at_close for CLV only, not feature ───────────────────────────────

def test_odds_at_close_not_used_in_features():
    """odds_at_close must never appear in feature extraction paths."""
    import backend.tools.build_historical_shadow_backtest_set as builder_mod
    src = inspect.getsource(builder_mod)
    # If odds_at_close appears, it should only be in evaluation/CLV context
    # not in lambda computation, enrichment, or feature building
    if "odds_at_close" in src:
        # Verify it's only referenced in comments or clv-evaluation context
        for line in src.splitlines():
            if "odds_at_close" in line and not line.strip().startswith("#"):
                # Check it's only in output/result dict, not in enrichment call
                assert "compute_legacy_lambda" not in line
                assert "_enrich_stats_for_match" not in line
                assert "home_stats" not in line


# ── 5. Production writes absent ──────────────────────────────────────────────

def test_builder_no_db_writes():
    """build_historical_shadow_backtest_set must never write to any table."""
    import backend.tools.build_historical_shadow_backtest_set as builder_mod
    src = inspect.getsource(builder_mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert "db.merge(" not in src


def test_evaluator_no_db_writes():
    """evaluate_historical_shadow_backtest must never write to any table."""
    import backend.tools.evaluate_historical_shadow_backtest as eval_mod
    src = inspect.getsource(eval_mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert "AccuracyLog" not in src
    assert "Prediction(" not in src


# ── 6. No ML dependencies ─────────────────────────────────────────────────────

def test_builder_no_ml_deps():
    import backend.tools.build_historical_shadow_backtest_set as mod
    src = inspect.getsource(mod)
    for banned in ("import lightgbm", "import xgboost", "import catboost", "sklearn"):
        assert banned not in src.lower()


def test_evaluator_no_ml_deps():
    import backend.tools.evaluate_historical_shadow_backtest as mod
    src = inspect.getsource(mod)
    for banned in ("import lightgbm", "import xgboost", "import catboost", "sklearn"):
        assert banned not in src.lower()


# ── 7. No sharp/consensus wording ────────────────────────────────────────────

def test_builder_no_sharp_wording():
    import backend.tools.build_historical_shadow_backtest_set as mod
    src = inspect.getsource(mod)
    for banned in ("pinnacle_anchor", "sharp_anchor", "consensus_anchor", "book_clv"):
        assert banned not in src.lower()


def test_evaluator_no_sharp_wording():
    import backend.tools.evaluate_historical_shadow_backtest as mod
    src = inspect.getsource(mod)
    for banned in ("pinnacle_anchor", "sharp_anchor", "consensus_anchor"):
        assert banned not in src.lower()


# ── 8. Eligible = False if lambda placeholder ─────────────────────────────────

def test_record_ineligible_if_lambda_placeholder():
    """Records with LAMBDA_PLACEHOLDER_1_3 must not be marked eligible."""
    from backend.tools.build_historical_shadow_backtest_set import build_match_record
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.id = 99998
    mock_match.home_team = "X"
    mock_match.away_team = "Y"
    mock_match.league = "Liga 1"
    mock_match.match_date = datetime(2026, 3, 1, 14, 0, 0, tzinfo=timezone.utc)
    mock_match.home_score = 1
    mock_match.away_score = 0
    mock_match.status = "finished"

    with patch("backend.tools.build_historical_shadow_backtest_set._get_1xbet_h2h",
               return_value={"implied_home": 0.5, "implied_draw": 0.25, "implied_away": 0.25,
                             "home": 2.0, "draw": 4.0, "away": 4.0,
                             "fetched_at": "2026-03-01T10:00:00+00:00",
                             "bookmaker": "1xBet"}), \
         patch("backend.tools.build_historical_shadow_backtest_set._enrich_stats_for_match",
               return_value=({}, {})), \
         patch("backend.tools.build_historical_shadow_backtest_set.build_lambda_trace",
               return_value={"graph_shadow": {"lambda_home": 1.3, "lambda_away": 1.3},
                             "delta": {"home_pct": 0, "away_pct": 0},
                             "trace_version": "lambda_trace_v1",
                             "components": [], "warnings": []}):
        rec = build_match_record(mock_db, mock_match, require_odds=True)

    # With empty stats → LAMBDA_PLACEHOLDER_1_3 in warnings → ineligible
    assert rec["eligible"] is False
    assert "LAMBDA_PLACEHOLDER" in (rec.get("skip_reason") or "")


# ── 9. Brier + LogLoss math ────────────────────────────────────────────────────

def test_brier_1x2_correct_outcome():
    from backend.tools.evaluate_historical_shadow_backtest import _brier_1x2
    # Perfect prediction: home_win=1.0 → brier = 0
    probs = {"home_win": 1.0, "draw": 0.0, "away_win": 0.0}
    b = _brier_1x2(probs, "home_win")
    assert b == pytest.approx(0.0, abs=1e-6)


def test_brier_1x2_worst_outcome():
    from backend.tools.evaluate_historical_shadow_backtest import _brier_1x2
    # Worst: predicted home=1.0 but result=away_win → max brier = (1+1)/3 = 0.667
    probs = {"home_win": 1.0, "draw": 0.0, "away_win": 0.0}
    b = _brier_1x2(probs, "away_win")
    assert b == pytest.approx(2 / 3, abs=1e-4)


def test_logloss_1x2_correct_outcome():
    from backend.tools.evaluate_historical_shadow_backtest import _logloss_1x2
    probs = {"home_win": 1.0, "draw": 0.0, "away_win": 0.0}
    ll = _logloss_1x2(probs, "home_win")
    assert ll == pytest.approx(0.0, abs=0.01)  # -log(1.0)


def test_logloss_1x2_clipped_zero():
    from backend.tools.evaluate_historical_shadow_backtest import _logloss_1x2
    # P=0 → clipped to 1e-7 → large but finite
    probs = {"home_win": 0.0, "draw": 0.5, "away_win": 0.5}
    ll = _logloss_1x2(probs, "home_win")
    assert ll is not None
    assert ll < 20  # Should be ≈ 16 (-log(1e-7))


# ── 10. ECE correct when perfectly calibrated ────────────────────────────────

def test_ece_perfect_calibration():
    from backend.tools.evaluate_historical_shadow_backtest import _ece
    # If predicted prob == actual rate → ECE should be 0
    preds  = [0.5, 0.5, 0.5, 0.5]
    actual = [1.0, 0.0, 1.0, 0.0]  # 50% actual rate
    ece = _ece(preds, actual)
    assert ece == pytest.approx(0.0, abs=0.01)


# ── 11. ROI simulation no positive edge → no bets ────────────────────────────

def test_roi_simulation_no_edge_no_bets():
    from backend.tools.evaluate_historical_shadow_backtest import _roi_simulation
    # Shadow prob < implied for EVERY side → negative edge → no bets
    records = [{
        "eligible": True,
        "shadow_probs": {"home_win": 0.30, "draw": 0.35, "away_win": 0.35},
        "odds_1xbet": {
            "implied_home": 0.55, "implied_draw": 0.40, "implied_away": 0.40,
            "home": 1.8, "draw": 2.5, "away": 2.5,
        },
        "result": {"result_key": "home_win"},
    }]
    roi = _roi_simulation(records)
    assert roi["bet_count"] == 0


def test_roi_simulation_positive_edge_bet():
    from backend.tools.evaluate_historical_shadow_backtest import _roi_simulation
    # Shadow home=0.60 > implied 0.50 → positive edge → bet
    records = [{
        "eligible": True,
        "shadow_probs": {"home_win": 0.60, "draw": 0.20, "away_win": 0.20},
        "odds_1xbet": {
            "implied_home": 0.50, "implied_draw": 0.25, "implied_away": 0.25,
            "home": 2.0, "draw": 4.0, "away": 4.0,
        },
        "result": {"result_key": "home_win"},  # Won
    }]
    roi = _roi_simulation(records)
    assert roi["bet_count"] == 1
    assert roi["hit_count"] == 1
    assert roi["total_pnl"] == pytest.approx(1.0, abs=0.01)  # odds=2.0 → pnl=1.0


# ── 12. JSON serializable ─────────────────────────────────────────────────────

def test_builder_output_json_serializable():
    """build_match_record output must be JSON-serializable."""
    from backend.tools.build_historical_shadow_backtest_set import build_match_record

    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.id = 99997
    mock_match.home_team = "A"
    mock_match.away_team = "B"
    mock_match.league = "Premier League"
    mock_match.match_date = datetime(2026, 3, 1, 14, 0, 0, tzinfo=timezone.utc)
    mock_match.home_score = 2
    mock_match.away_score = 1
    mock_match.status = "finished"

    with patch("backend.tools.build_historical_shadow_backtest_set._get_1xbet_h2h",
               return_value=None):
        rec = build_match_record(mock_db, mock_match, require_odds=True)

    # Should return skip with NO_ODDS, but still JSON-serializable
    json_str = json.dumps(rec, default=str)
    assert json_str


# ── 13. Baseline D (FIFA prior NT) is documented as not-yet-implemented ───────

def test_evaluator_baseline_d_documented():
    """Baseline D (FIFA naive NT) must be listed but marked not-implemented."""
    import backend.tools.evaluate_historical_shadow_backtest as eval_mod
    src = inspect.getsource(eval_mod)
    # Must have some mention of FIFA / naive NT as a planned baseline
    assert "naive" in src.lower() or "FIFA" in src


# ── 14. used_for_final_prediction=False everywhere ───────────────────────────

@pytest.mark.integration
def test_integration_build_record_not_for_production():
    """Real match record must have used_for_final_prediction=False."""
    from backend.models.database import SessionLocal, Match, MatchOdds
    from backend.tools.build_historical_shadow_backtest_set import build_match_record
    from sqlalchemy import exists

    db = SessionLocal()
    try:
        match = db.query(Match).filter(
            Match.status == "finished",
            Match.home_score.isnot(None),
            exists().where(MatchOdds.match_id == Match.id),
        ).first()
        if match is None:
            pytest.skip("No finished match with odds in DB")
        rec = build_match_record(db, match, require_odds=True)
    finally:
        db.close()

    assert rec["used_for_final_prediction"] is False
    assert rec["production_write"] is False
    assert rec.get("warn_non_pit") is True


# ── 15. Run integrity on known matches ────────────────────────────────────────

@pytest.mark.integration
def test_integration_historical_run_on_wc_matches():
    """WC matches (finished status not yet set) should return SKIP_NO_SCORES or eligible."""
    from backend.tools.build_historical_shadow_backtest_set import run
    report = run(match_ids=[15796, 15789], require_odds=True)
    for rec in report["results"]:
        # Either skipped (no score yet) or eligible
        assert "match_id" in rec
        assert rec["used_for_final_prediction"] is False
