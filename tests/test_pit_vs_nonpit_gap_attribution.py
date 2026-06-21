"""Tests for audit_pit_vs_nonpit_gap.py (Phase 20.5)."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch


def _match(mid, hs, as_):
    m = MagicMock()
    m.id = mid; m.home_team = f"H{mid}"; m.away_team = f"A{mid}"
    m.home_score = hs; m.away_score = as_
    from datetime import datetime
    m.match_date = datetime(2026, 6, 1)
    return m


def _run(root_cause=("LAMBDA_MODE_MISMATCH",), n=3):
    from backend.tools import audit_pit_vs_nonpit_gap as mod
    matches = [_match(100 + i, 1, 0) for i in range(n)]

    def _legacy(db, m):
        return {"available": True, "lambda_home": 1.0, "lambda_away": 1.1}  # total 2.1

    def _pit(db, mid, cutoff, use_pit_synthetic_xg=True, match=None):
        return {"available": True, "lambda_home": 1.3, "lambda_away": 1.5,  # total 2.8
                "total_lambda": 2.8, "synthetic_xg_status": "SAFE_UNAVAILABLE",
                "feature_cutoffs": {}}

    consistency = {"root_cause": list(root_cause),
                   "consistency": {"same_lambda": False}}

    with patch("backend.models.database.SessionLocal", return_value=MagicMock()), \
         patch("backend.tools.replay_pit_safe_model_core._ended_matches", return_value=matches), \
         patch("backend.tools.replay_pit_safe_model_core._legacy_non_pit_lambda", side_effect=_legacy), \
         patch("backend.tools.replay_pit_safe_model_core._production_pit_lambda", side_effect=_pit), \
         patch("backend.tools.replay_pit_safe_model_core._aware",
               side_effect=lambda v: v), \
         patch("backend.tools.audit_case_study_consistency.run", return_value=consistency):
        return mod.run(min_ended_matches=n)


# ── 6. Gap summary has Brier/U2.5/MAE deltas ──────────────────────────────────

def test_gap_summary_deltas():
    out = _run()
    gs = out["gap_summary"]["legacy_non_pit_vs_best_pit"]
    assert "u25_brier_delta" in gs
    assert "total_mae_delta" in gs


# ── 7. Likely causes stable ───────────────────────────────────────────────────

def test_likely_causes_stable():
    out = _run()
    causes = out["gap_summary"]["likely_causes"]
    assert "PIT_USES_GOALS_FALLBACK" in causes
    assert "NON_PIT_USES_SEASON_AGGREGATE" in causes
    # LAMBDA_MODE_MISMATCH in case study → NON_PIT_USES_ADJ_LAMBDA cause
    assert "NON_PIT_USES_ADJ_LAMBDA" in causes


# ── 8. Largest gap matches present ────────────────────────────────────────────

def test_largest_gap_matches_present():
    out = _run()
    assert len(out["largest_gap_matches"]) >= 1
    r = out["largest_gap_matches"][0]
    for k in ("match_id", "actual_score", "legacy_non_pit_total_lambda",
              "pit_total_lambda", "u25_prob_non_pit", "u25_prob_pit", "gap_reason"):
        assert k in r


# ── 9. Recommendation exists; bugfix gate ─────────────────────────────────────

def test_recommendation_bugfix_when_mismatch():
    out = _run(root_cause=("LAMBDA_MODE_MISMATCH",))
    assert out["recommended_next_model_work"]["focus"] == "CASE_STUDY_BUGFIX_REQUIRED"


def test_recommendation_feature_recovery_when_consistent():
    out = _run(root_cause=())
    assert out["recommended_next_model_work"]["focus"] == "PIT_FEATURE_RECOVERY"


def test_recommendation_not_bugfix_when_only_prob_engine_mismatch():
    # Phase 21: after the canonical alignment, only PROB_ENGINE_MISMATCH remains
    # (pure-poisson reference vs NB engine) — that is NOT the replay bug.
    out = _run(root_cause=("PROB_ENGINE_MISMATCH",))
    assert out["recommended_next_model_work"]["focus"] != "CASE_STUDY_BUGFIX_REQUIRED"
    assert out["recommended_next_model_work"]["focus"] == "PIT_FEATURE_RECOVERY"


# ── 10. Legacy non-PIT marked non-production ───────────────────────────────────

def test_legacy_marked_non_production():
    out = _run()
    ref = out["legacy_non_pit_reference"]
    assert ref["production_candidate"] is False
    assert ref["pit_safe"] is False


# ── 3. Output JSON serializable ───────────────────────────────────────────────

def test_json_serializable():
    out = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["tool"] == "audit_pit_vs_nonpit_gap"


# ── 11-15. Guardrails ─────────────────────────────────────────────────────────

def test_guardrails():
    import inspect
    import backend.tools.audit_pit_vs_nonpit_gap as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src and "db.commit(" not in src
    assert ".best_bet =" not in src
    assert "_python_select_markets(" not in src
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat"):
        assert banned not in src
