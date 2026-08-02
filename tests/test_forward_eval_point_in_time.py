"""
Phase 6 — Point-in-time forward eval leakage guard tests.

Invariants:
  1.  snapshot_at must be < kickoff_at (POST_KICKOFF_BLOCKED if violated)
  2.  odds fetched_at inside odds_snapshot_json must be < kickoff_at
  3.  result (home_score/away_score) must NOT appear in feature_snapshot_json
  4.  closing odds must NOT appear in feature_snapshot_json
  5.  update_forward_eval_results must NEVER mutate feature_snapshot_json
  6.  post-kickoff freeze is blocked
  7.  duplicate (match_id, snapshot_label) not overwritten by default (DUPLICATE_LABEL)
  8.  1xBet only — no sharp/consensus wording
  9.  warn_non_pit=True on every frozen snapshot
  10. evaluation returns PENDING_RESULTS when no result available
"""
from __future__ import annotations

import inspect
import json
import pytest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_mock_match(
    match_id=99001,
    home="TeamA", away="TeamB",
    league="Premier League",
    status="scheduled",
    kickoff_offset_minutes=120,   # positive = future, negative = past
    home_score=None, away_score=None,
):
    now = datetime.now(timezone.utc)
    m = MagicMock()
    m.id = match_id
    m.home_team = home
    m.away_team = away
    m.league = league
    m.status = status
    m.match_date = now + timedelta(minutes=kickoff_offset_minutes)
    m.home_score = home_score
    m.away_score = away_score
    return m


def _mock_enrich(home_stats=None, away_stats=None):
    return (home_stats or {"adj_lambda": 1.4}, away_stats or {"adj_lambda": 1.0})


def _mock_trace(lam_h=1.4, lam_a=1.0):
    return {
        "graph_shadow": {"lambda_home": lam_h, "lambda_away": lam_a},
        "delta": {"home_pct": 0.0, "away_pct": 0.0},
        "trace_version": "lambda_trace_v1",
        "components": [], "warnings": [],
    }


def _mock_lambda(lam_h=1.4, lam_a=1.0):
    # Simulate compute_legacy_lambda return
    return (lam_h, lam_a, {"steps": [], "warnings": []})


def _mock_1xbet_odds(fetched_offset_minutes=-60):
    """odds fetched 60 minutes before kickoff by default."""
    fetched_at = (datetime.now(timezone.utc) +
                  timedelta(minutes=fetched_offset_minutes)).isoformat()
    return {
        "bookmaker": "1xBet",
        "home": 2.0, "draw": 3.4, "away": 3.8,
        "implied_home": 0.50, "implied_draw": 0.30, "implied_away": 0.20,
        "vig_pct": 5.0,
        "fetched_at": fetched_at,
    }


# ── 1. snapshot_at < kickoff_at ───────────────────────────────────────────────

def test_freeze_pre_kickoff_allowed():
    from backend.tools.freeze_forward_eval_snapshots import freeze_match
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None  # no duplicate
    match = _make_mock_match(kickoff_offset_minutes=120)

    with patch("backend.tools.freeze_forward_eval_snapshots._get_1xbet_h2h",
               return_value=_mock_1xbet_odds()), \
         patch("backend.tools.freeze_forward_eval_snapshots._enrich_stats_for_match",
               return_value=_mock_enrich()), \
         patch("backend.tools.freeze_forward_eval_snapshots.build_lambda_trace",
               return_value=_mock_trace()), \
         patch("backend.core.prediction.lambda_computer.compute_legacy_lambda",
               return_value=_mock_lambda()), \
         patch("backend.tools.freeze_forward_eval_snapshots._compute_reliability",
               return_value={}), \
         patch("backend.tools.freeze_forward_eval_snapshots._compute_graph_audit",
               return_value={"hard_failure_count": 0, "warning_count": 0}):
        result = freeze_match(db, match, snapshot_label="T_CURRENT")

    assert result["is_pre_kickoff"] is True
    assert result["skip_reason"] is None


def test_freeze_post_kickoff_blocked():
    from backend.tools.freeze_forward_eval_snapshots import freeze_match, SKIP_POST_KICKOFF
    db = MagicMock()
    match = _make_mock_match(kickoff_offset_minutes=-30)  # 30 min PAST kickoff

    result = freeze_match(db, match, snapshot_label="T_CURRENT")

    assert result["skip_reason"] == SKIP_POST_KICKOFF
    assert result["eligible"] is False
    assert result["is_pre_kickoff"] is False


# ── 2. odds fetched_at check (informal — captured in odds_snapshot_json) ─────

def test_freeze_captures_odds_fetched_at_in_snapshot_not_feature():
    """Odds fetched_at must be stored in odds_snapshot_json, not feature_snapshot_json."""
    from backend.tools.freeze_forward_eval_snapshots import freeze_match
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    db.query.return_value.filter.return_value.first.return_value = None

    captured_snap = {}

    def capture_add(obj):
        captured_snap["odds"] = obj.odds_snapshot_json
        captured_snap["feature"] = obj.feature_snapshot_json
    db.add.side_effect = capture_add
    db.commit.return_value = None
    db.refresh.return_value = None

    match = _make_mock_match(kickoff_offset_minutes=90)

    with patch("backend.tools.freeze_forward_eval_snapshots._get_1xbet_h2h",
               return_value=_mock_1xbet_odds()), \
         patch("backend.tools.freeze_forward_eval_snapshots._enrich_stats_for_match",
               return_value=_mock_enrich()), \
         patch("backend.tools.freeze_forward_eval_snapshots.build_lambda_trace",
               return_value=_mock_trace()), \
         patch("backend.core.prediction.lambda_computer.compute_legacy_lambda",
               return_value=_mock_lambda()), \
         patch("backend.tools.freeze_forward_eval_snapshots._compute_reliability",
               return_value={}), \
         patch("backend.tools.freeze_forward_eval_snapshots._compute_graph_audit",
               return_value={"hard_failure_count": 0, "warning_count": 0}):
        freeze_match(db, match, snapshot_label="T_CURRENT")

    if captured_snap.get("odds"):
        odds_data = json.loads(captured_snap["odds"])
        assert "fetched_at" in odds_data  # recorded in odds snapshot

    if captured_snap.get("feature"):
        feature_data = json.loads(captured_snap["feature"])
        assert "fetched_at" not in str(feature_data)  # NOT in feature snapshot


# ── 3. result NOT in feature_snapshot_json ────────────────────────────────────

def test_freeze_result_not_in_feature_snapshot():
    """home_score and away_score must not appear in feature_snapshot_json."""
    import backend.tools.freeze_forward_eval_snapshots as mod
    src = inspect.getsource(mod)

    # Find where feature_snapshot_json is built and verify score fields excluded
    feature_snap_lines = []
    in_feature_snap = False
    for line in src.splitlines():
        if "feature_snap" in line and "=" in line and "{" in line:
            in_feature_snap = True
        if in_feature_snap:
            feature_snap_lines.append(line)
            if "}" in line and "json.dumps" not in line:
                break

    feature_block = "\n".join(feature_snap_lines)
    # home_score/away_score must not be a key in the feature snapshot dict
    assert "home_score" not in feature_block
    assert "away_score" not in feature_block


def test_update_results_never_touches_feature_snapshot():
    """update_forward_eval_results must never assign to feature_snapshot_json."""
    import backend.tools.update_forward_eval_results as mod
    src = inspect.getsource(mod)
    # Any line that assigns to feature_snapshot_json is a leakage violation
    for line in src.splitlines():
        stripped = line.strip()
        if "feature_snapshot_json" in stripped and not stripped.startswith("#"):
            # Only allowed in string literals (docstring / note text)
            assert ("feature_snapshot_touched" in stripped or
                    stripped.startswith('"') or stripped.startswith("'") or
                    "NEVER" in stripped or "not" in stripped.lower()), (
                f"Unexpected reference to feature_snapshot_json: {stripped}"
            )


# ── 4. closing odds not in feature_snapshot_json ──────────────────────────────

def test_freeze_no_closing_odds_in_feature_snapshot():
    """Feature snapshot must not contain odds_at_close or closing_odds."""
    import backend.tools.freeze_forward_eval_snapshots as mod
    src = inspect.getsource(mod)
    # Locate feature_snap dict construction
    assert "odds_at_close" not in src or (
        all("feature_snap" not in line
            for line in src.splitlines() if "odds_at_close" in line)
    )


# ── 5. update_results does not mutate snapshots ──────────────────────────────

def test_update_results_no_snapshot_mutation():
    """update_forward_eval_results must only write to GraphForwardEvalResult, not snapshot."""
    import backend.tools.update_forward_eval_results as mod
    src = inspect.getsource(mod)
    assert "GraphForwardEvalSnapshot" not in src or (
        # Only allowed to query, not update
        all("feature_snapshot_json" not in line
            for line in src.splitlines() if "GraphForwardEvalSnapshot" in line)
    )
    # No UPDATE SET on snapshot table
    for line in src.splitlines():
        if "update" in line.lower() and "snapshot" in line.lower():
            assert "feature_snapshot_json" not in line


# ── 6. Post-kickoff blocked (unit test via mock) ──────────────────────────────

def test_post_kickoff_freeze_returns_skip_reason():
    from backend.tools.freeze_forward_eval_snapshots import freeze_match
    db = MagicMock()
    past_match = _make_mock_match(kickoff_offset_minutes=-60)
    r = freeze_match(db, past_match)
    assert r["skip_reason"] == "POST_KICKOFF_BLOCKED"
    assert r["eligible"] is False
    db.add.assert_not_called()
    db.commit.assert_not_called()


# ── 7. Duplicate label not overwritten ────────────────────────────────────────

def test_duplicate_label_blocked_by_default():
    from backend.tools.freeze_forward_eval_snapshots import freeze_match, SKIP_DUPLICATE
    from backend.models.database import GraphForwardEvalSnapshot
    db = MagicMock()
    existing_snap = MagicMock()
    existing_snap.id = 42

    # Patch the DB query for the duplicate check to return an existing snapshot
    match = _make_mock_match(kickoff_offset_minutes=180)

    with patch("backend.tools.freeze_forward_eval_snapshots._get_1xbet_h2h",
               return_value=_mock_1xbet_odds()), \
         patch("backend.tools.freeze_forward_eval_snapshots.GraphForwardEvalSnapshot",
               create=True) as mock_cls:
        # Patch the sqlalchemy query chain so duplicate check returns existing_snap
        db.query.return_value.filter.return_value.first.return_value = existing_snap
        r = freeze_match(db, match, snapshot_label="T_24H", force=False)

    assert r["skip_reason"] == SKIP_DUPLICATE
    assert r["eligible"] is False
    db.add.assert_not_called()


def test_duplicate_label_allowed_with_force():
    """With force=True a new row must be created even if label exists."""
    from backend.tools.freeze_forward_eval_snapshots import freeze_match
    db = MagicMock()
    existing_snap = MagicMock()
    existing_snap.id = 42
    db.query.return_value.filter.return_value.first.return_value = existing_snap

    match = _make_mock_match(kickoff_offset_minutes=180)

    with patch("backend.tools.freeze_forward_eval_snapshots._get_1xbet_h2h",
               return_value=_mock_1xbet_odds()), \
         patch("backend.tools.freeze_forward_eval_snapshots._enrich_stats_for_match",
               return_value=_mock_enrich()), \
         patch("backend.tools.freeze_forward_eval_snapshots.build_lambda_trace",
               return_value=_mock_trace()), \
         patch("backend.core.prediction.lambda_computer.compute_legacy_lambda",
               return_value=_mock_lambda()), \
         patch("backend.tools.freeze_forward_eval_snapshots._compute_reliability",
               return_value={}), \
         patch("backend.tools.freeze_forward_eval_snapshots._compute_graph_audit",
               return_value={"hard_failure_count": 0, "warning_count": 0}):
        r = freeze_match(db, match, snapshot_label="T_24H", force=True)

    # With force, should NOT return DUPLICATE_LABEL
    assert r.get("skip_reason") != "DUPLICATE_LABEL"
    db.add.assert_called_once()


# ── 8. 1xBet only — no sharp/consensus wording ───────────────────────────────

def test_freeze_no_sharp_wording():
    import backend.tools.freeze_forward_eval_snapshots as mod
    src = inspect.getsource(mod)
    for banned in ("pinnacle_anchor", "sharp_anchor", "consensus_anchor", "book_clv"):
        assert banned not in src.lower()


def test_update_no_sharp_wording():
    import backend.tools.update_forward_eval_results as mod
    src = inspect.getsource(mod)
    for banned in ("pinnacle_anchor", "sharp_anchor", "consensus_anchor"):
        assert banned not in src.lower()


def test_evaluator_no_sharp_wording():
    import backend.tools.evaluate_forward_eval_snapshots as mod
    src = inspect.getsource(mod)
    for banned in ("pinnacle_anchor", "sharp_anchor", "consensus_anchor"):
        assert banned not in src.lower()


# ── 9. warn_non_pit=True on every frozen snapshot ────────────────────────────

def test_freeze_result_always_has_warn_non_pit():
    """Every freeze result dict must carry warn_non_pit=True."""
    from backend.tools.freeze_forward_eval_snapshots import freeze_match
    db = MagicMock()
    # Post-kickoff case
    past_match = _make_mock_match(kickoff_offset_minutes=-10)
    r = freeze_match(db, past_match)
    assert r["warn_non_pit"] is True

    # No-odds case
    db2 = MagicMock()
    future_match = _make_mock_match(kickoff_offset_minutes=120)
    with patch("backend.tools.freeze_forward_eval_snapshots._get_1xbet_h2h",
               return_value=None):
        r2 = freeze_match(db2, future_match)
    assert r2["warn_non_pit"] is True


# ── 10. evaluation returns PENDING_RESULTS when no results available ──────────

def test_evaluator_pending_when_no_results():
    from backend.tools.evaluate_forward_eval_snapshots import evaluate
    records = [
        {
            "match_id": 1, "result_available": False, "result_1x2": None,
            "legacy_probs": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2},
            "shadow_probs": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2},
            "odds_snapshot": {"implied_home": 0.5, "implied_draw": 0.3, "implied_away": 0.2,
                              "home": 2.0, "draw": 3.3, "away": 5.0},
            "snapshot_label": "T_CURRENT",
        }
    ]
    metrics = evaluate(records)
    assert metrics["status"] == "PENDING_RESULTS"
    assert metrics["frozen_snapshots"] == 1
    assert metrics["evaluated"] == 0


def test_evaluator_metrics_computed_when_results_available():
    from backend.tools.evaluate_forward_eval_snapshots import evaluate
    records = [
        {
            "match_id": 1, "result_available": True, "result_1x2": "home_win",
            "legacy_probs": {"home_win": 0.55, "draw": 0.25, "away_win": 0.20},
            "shadow_probs": {"home_win": 0.60, "draw": 0.22, "away_win": 0.18},
            "odds_snapshot": {"implied_home": 0.50, "implied_draw": 0.28, "implied_away": 0.22,
                              "home": 2.0, "draw": 3.5, "away": 4.5},
            "snapshot_label": "T_CURRENT",
        }
    ]
    metrics = evaluate(records)
    assert metrics.get("status") != "PENDING_RESULTS"
    assert metrics["n_evaluated"] == 1
    bl = metrics["baselines"]
    assert bl["A_legacy_model"]["avg_brier_1x2"] is not None
    assert bl["B_graph_shadow"]["avg_brier_1x2"] is not None
    assert bl["C_market_implied_1xbet"]["avg_brier_1x2"] is not None


# ── 11. Production write guards ───────────────────────────────────────────────

def test_freeze_no_write_to_prediction_table():
    import backend.tools.freeze_forward_eval_snapshots as mod
    src = inspect.getsource(mod)
    # Must not IMPORT AccuracyLog or market_service (OK to mention in docstring)
    for banned in ("from backend.services.market_service", "import openai",
                   "import llm_service"):
        assert banned not in src
    # Must not instantiate Prediction or add to AccuracyLog
    assert "AccuracyLog(" not in src
    assert "Prediction(" not in src


def test_update_results_no_production_tables():
    import backend.tools.update_forward_eval_results as mod
    src = inspect.getsource(mod)
    # Must not instantiate Prediction rows or AccuracyLog
    assert "AccuracyLog(" not in src
    assert "Prediction(" not in src
    assert "market_service" not in src


def test_evaluator_no_db_writes():
    import backend.tools.evaluate_forward_eval_snapshots as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src
    assert "AccuracyLog" not in src


# ── 12. No ML dependencies ───────────────────────────────────────────────────

def test_no_ml_deps_in_freeze():
    import backend.tools.freeze_forward_eval_snapshots as mod
    src = inspect.getsource(mod)
    for banned in ("import lightgbm", "import xgboost", "import catboost", "sklearn"):
        assert banned not in src.lower()


# ── 13. Supported snapshot labels ────────────────────────────────────────────

def test_supported_snapshot_labels():
    from backend.tools.freeze_forward_eval_snapshots import _LABELS
    expected = {"T_48H", "T_24H", "T_12H", "T_6H", "T_1H", "T_30M", "T_CURRENT"}
    assert expected == _LABELS


# ── 14. Feature snapshot excludes closing odds ────────────────────────────────

def test_feature_snapshot_excludes_close_fields():
    """Freeze tool source: feature_snap dict must not set any 'close' or 'at_close' key."""
    import backend.tools.freeze_forward_eval_snapshots as mod
    src = inspect.getsource(mod)
    # Look for the feature_snap assignment block
    in_block = False
    for line in src.splitlines():
        if "feature_snap" in line and "{" in line and "=" in line:
            in_block = True
        if in_block:
            assert "odds_at_close" not in line
            assert "closing_odds" not in line
            if "}" in line and "json.dumps" not in line:
                in_block = False


# ── 15. Brier math sanity ────────────────────────────────────────────────────

def test_brier_perfect_prediction():
    from backend.tools.evaluate_forward_eval_snapshots import _brier_1x2
    probs = {"home_win": 1.0, "draw": 0.0, "away_win": 0.0}
    assert _brier_1x2(probs, "home_win") == pytest.approx(0.0, abs=1e-6)


def test_brier_worst_prediction():
    from backend.tools.evaluate_forward_eval_snapshots import _brier_1x2
    probs = {"home_win": 1.0, "draw": 0.0, "away_win": 0.0}
    assert _brier_1x2(probs, "away_win") == pytest.approx(2 / 3, abs=1e-4)


# ── 16. Integration: actual freeze on a scheduled match ──────────────────────

@pytest.mark.integration
def test_integration_freeze_scheduled_match_with_odds():
    """Run actual freeze on a match with 1xBet odds and verify snapshot written."""
    from backend.models.database import (SessionLocal, Match, MatchOdds,
                                          GraphForwardEvalSnapshot)
    from sqlalchemy import exists
    from backend.tools.freeze_forward_eval_snapshots import freeze_match

    db = SessionLocal()
    try:
        match = db.query(Match).filter(
            Match.status == "scheduled",
            exists().where(MatchOdds.match_id == Match.id,
                           MatchOdds.market == "h2h"),
        ).first()
        if match is None:
            pytest.skip("No scheduled match with h2h odds in DB")

        r = freeze_match(db, match, snapshot_label="T_TEST", force=True)

        if r.get("skip_reason") == "POST_KICKOFF_BLOCKED":
            pytest.skip("All scheduled matches already past kickoff")

        assert r["used_for_final_prediction"] is False
        assert r["production_write"] is False
        assert r["warn_non_pit"] is True
        assert r["is_pre_kickoff"] is True

        # Verify it was written
        snap = db.query(GraphForwardEvalSnapshot).filter(
            GraphForwardEvalSnapshot.match_id == match.id,
            GraphForwardEvalSnapshot.snapshot_label == "T_TEST",
        ).first()
        assert snap is not None
        assert snap.is_pre_kickoff is True
        feature_data = json.loads(snap.feature_snapshot_json or "{}")
        # Result MUST NOT be in feature snapshot
        assert "home_score" not in feature_data
        assert "away_score" not in feature_data
    finally:
        db.close()


@pytest.mark.integration
def test_integration_update_results_and_evaluate():
    """Run outcome ingestor + evaluator on any available finished+frozen matches."""
    from backend.tools.update_forward_eval_results import run as update_run
    from backend.tools.evaluate_forward_eval_snapshots import run as eval_run

    update_report = update_run(scope="frozen-pending")
    assert "summary" in update_report
    assert update_report["summary"]["production_write"] is False
    assert update_report["summary"]["feature_snapshot_touched"] is False

    eval_report = eval_run()
    assert "metrics" in eval_report
    assert eval_report["production_write"] is False
    assert eval_report["used_for_final_prediction"] is False


def test_run_forward_eval_snapshot_handles_missing_adj_lambda(monkeypatch):
    from backend.core.eval.forward_eval import run_forward_eval_snapshot
    from backend.core.shadow import provider_config as provider_config

    monkeypatch.setattr(provider_config, "WHOSCORED_PRODUCTION_WIRE_ENABLED", False)
    monkeypatch.setattr(provider_config, "WHOSCORED_CANDIDATE_SHADOW_ENABLED", True)
    monkeypatch.setattr(provider_config, "WS_BLEND_ALPHA", 0.25)
    monkeypatch.setattr(
        "backend.core.eval.forward_eval.load_ws_canonical_for_league",
        lambda league, season: [],
    )
    monkeypatch.setattr(
        "backend.core.eval.forward_eval._find_team_canonical",
        lambda canonical, team: None,
    )

    db = MagicMock()
    db.add = MagicMock()
    db.commit = MagicMock()
    match = SimpleNamespace(
        id=23005,
        league="Austrian Bundesliga",
        season=None,
        match_date=datetime(2026, 8, 2, 12, 0, 0, tzinfo=timezone.utc),
        home_team="RB Salzburg",
        away_team="TSV Hartberg",
    )
    home_stats = {"adj_lambda": None}
    away_stats = {"adj_lambda": None}
    result = {
        "prediction_mode": "python_select",
        "data_quality": "HIGH",
        "poisson_probs": {
            "lambda_home": 1.97,
            "lambda_away": 1.098,
            "p1x2": {"home": 57.2, "draw": 22.3, "away": 20.5},
            "p_btts": {"yes": 57.6},
            "ou_table": {"2.5": 60.8},
        },
    }

    run_forward_eval_snapshot(match, home_stats, away_stats, result, None, db)

    assert db.commit.called
    assert db.add.call_count == 2
    prod_snap = db.add.call_args_list[0].args[0]
    assert prod_snap.snapshot_type == "production_current"
    assert prod_snap.lambda_home == 1.97
    assert prod_snap.lambda_away == 1.098


def test_load_ws_canonical_for_austrian_bundesliga_cache(tmp_path, monkeypatch):
    """Austrian Bundesliga must resolve to the live WhoScored cache slug."""
    import json
    import backend.core.eval.forward_eval as forward_eval

    payload = {
        "Overall_shots_zones_per_game": {
            "status": "OK",
            "teams": [
                {"teamId": 1, "teamName": "RB Salzburg", "shotsTotal": 15.2},
                {"teamId": 2, "teamName": "TSV Hartberg", "shotsTotal": 10.8},
            ],
        }
    }
    (tmp_path / "aut.1_2026-2027.json").write_text(json.dumps(payload))
    monkeypatch.setattr(forward_eval, "_WS_CACHE_DIR", tmp_path)

    canonical = forward_eval.load_ws_canonical_for_league(
        "Austrian Bundesliga", "2026-2027"
    )

    assert {row.team_name for row in canonical} == {"RB Salzburg", "TSV Hartberg"}


def test_ws_candidate_with_unusable_shots_is_not_forward_valid():
    from backend.core.eval.forward_eval import _validity_label

    match = SimpleNamespace(
        match_date=datetime(2026, 8, 2, 12, 0, 0, tzinfo=timezone.utc),
    )

    assert _validity_label(
        match,
        ws_home_available=True,
        ws_away_available=True,
        ws_stats_usable=False,
        computed_at=datetime(2026, 8, 2, 10, 0, 0, tzinfo=timezone.utc),
    ) == "WS_DATA_UNAVAILABLE"
