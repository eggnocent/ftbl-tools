"""Tests for audit_case_study_consistency.py (Phase 20.5)."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from backend.tools.audit_case_study_consistency import _consistency, _edge_row, run


_REQUIRED_FIELDS = (
    "raw_odds", "odds_snapshot_at", "devig_method", "devig_implied_prob",
    "required_edge", "required_prob_to_pass", "lambda_home", "lambda_away",
    "total_lambda", "under_2_5_prob", "edge", "passes_threshold", "decision",
)


# ── 4. Case study audit reports all required fields ───────────────────────────

def test_edge_row_has_all_fields():
    row = _edge_row(0.604, 0.4879, "shadow_v2_nb_engine", "shin", 0.72, 1.59,
                    "2026-06-18T01:01:32", 1.976)
    for f in _REQUIRED_FIELDS:
        assert f in row, f"missing {f}"
    assert row["edge"] == 0.1161


# ── 5. Mismatch produces stable reason codes ──────────────────────────────────

def test_lambda_mode_mismatch_detected():
    rows = {
        "a": {"odds_snapshot_at": "t", "raw_odds": 1.976, "devig_implied_prob": 0.4879,
              "total_lambda": 2.31, "prob_engine": "pure_poisson", "required_edge": 0.05,
              "edge": 0.1055},
        "b": {"odds_snapshot_at": "t", "raw_odds": 1.976, "devig_implied_prob": 0.4879,
              "total_lambda": 3.256, "prob_engine": "pure_poisson", "required_edge": 0.05,
              "edge": -0.1196},
    }
    out = _consistency(rows)
    assert out["consistency"]["same_lambda"] is False
    assert "LAMBDA_MODE_MISMATCH" in out["root_cause"]
    assert out["consistency"]["edge_consistent"] is False


def test_prob_engine_mismatch_detected():
    rows = {
        "a": {"odds_snapshot_at": "t", "raw_odds": 1.976, "devig_implied_prob": 0.4879,
              "total_lambda": 2.31, "prob_engine": "pure_poisson", "required_edge": 0.05,
              "edge": 0.10},
        "b": {"odds_snapshot_at": "t", "raw_odds": 1.976, "devig_implied_prob": 0.4879,
              "total_lambda": 2.31, "prob_engine": "shadow_v2_nb_engine", "required_edge": 0.05,
              "edge": 0.12},
    }
    out = _consistency(rows)
    assert "PROB_ENGINE_MISMATCH" in out["root_cause"]


def test_odds_snapshot_mismatch_detected():
    rows = {
        "a": {"odds_snapshot_at": "t1", "raw_odds": 1.976, "devig_implied_prob": 0.48,
              "total_lambda": 2.31, "prob_engine": "p", "required_edge": 0.05, "edge": 0.1},
        "b": {"odds_snapshot_at": "t2", "raw_odds": 2.10, "devig_implied_prob": 0.48,
              "total_lambda": 2.31, "prob_engine": "p", "required_edge": 0.05, "edge": 0.1},
    }
    out = _consistency(rows)
    assert "ODDS_SNAPSHOT_MISMATCH" in out["root_cause"]


def test_formula_bug_detected():
    # Identical lambda/engine/devig but edge differs → formula bug.
    rows = {
        "a": {"odds_snapshot_at": "t", "raw_odds": 1.976, "devig_implied_prob": 0.4879,
              "total_lambda": 2.31, "prob_engine": "p", "required_edge": 0.05, "edge": 0.10},
        "b": {"odds_snapshot_at": "t", "raw_odds": 1.976, "devig_implied_prob": 0.4879,
              "total_lambda": 2.31, "prob_engine": "p", "required_edge": 0.05, "edge": 0.20},
    }
    out = _consistency(rows)
    assert "BUG_IN_CASE_STUDY_EDGE_CALC" in out["root_cause"]


def test_consistent_no_root_cause():
    rows = {
        "a": {"odds_snapshot_at": "t", "raw_odds": 1.976, "devig_implied_prob": 0.4879,
              "total_lambda": 2.31, "prob_engine": "p", "required_edge": 0.05, "edge": 0.10},
        "b": {"odds_snapshot_at": "t", "raw_odds": 1.976, "devig_implied_prob": 0.4879,
              "total_lambda": 2.31, "prob_engine": "p", "required_edge": 0.05, "edge": 0.10},
    }
    out = _consistency(rows)
    assert out["root_cause"] == []
    assert out["consistency"]["edge_consistent"] is True


# ── 3. Output JSON serializable (mocked run) ──────────────────────────────────

def test_run_json_serializable():
    mock_match = MagicMock()
    mock_match.home_team = "A"; mock_match.away_team = "B"; mock_match.league = "FIFA World Cup"
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match
    crafted = _edge_row(0.5, 0.48, "pure_poisson", "shin", 1.2, 1.2, "t", 1.9)
    with patch("backend.models.database.SessionLocal", return_value=mock_db), \
         patch("backend.services.odds_service.get_odds_summary", return_value={"fetched_at": "t"}), \
         patch.dict("backend.tools.audit_case_study_consistency._EXTRACTORS",
                    {"pit_safe_replay": lambda db, m, o, mk: crafted,
                     "dc_nt_attribution": lambda db, m, o, mk: crafted}, clear=True):
        out = run(match_id=15789, tools=["pit_safe_replay", "dc_nt_attribution"])
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["tool"] == "audit_case_study_consistency"
    assert "root_cause" in parsed


def test_guardrails_no_writes_no_llm():
    import inspect
    import backend.tools.audit_case_study_consistency as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src and "db.commit(" not in src
    assert ".best_bet =" not in src
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat"):
        assert banned not in src
