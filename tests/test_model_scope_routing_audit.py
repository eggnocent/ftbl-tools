"""Tests for backend/tools/audit_model_scope_routing.py (Phase 34)."""
from __future__ import annotations

import inspect
import json
from unittest.mock import MagicMock, patch


def _mk_match(mid: int, home: str = "H", away: str = "A",
              league: str = "Premier League") -> MagicMock:
    m = MagicMock()
    m.id = mid
    m.home_team = home
    m.away_team = away
    m.league = league
    return m


def _run_audit(matches: list) -> dict:
    from backend.tools import audit_model_scope_routing as mod
    db = MagicMock()
    db.query.return_value.order_by.return_value.limit.return_value.all.return_value = matches
    with patch("backend.models.database.SessionLocal", return_value=db):
        return mod.run()


# ── 1. Summary counts correct ─────────────────────────────────────────────────

def test_summary_counts_nt_and_league():
    matches = [
        _mk_match(1, league="FIFA World Cup"),
        _mk_match(2, league="FIFA World Cup"),
        _mk_match(3, league="Premier League"),
    ]
    out = _run_audit(matches)
    assert out["summary"]["national_team"] == 2
    assert out["summary"]["domestic_league"] == 1
    assert out["routing_errors"] == []


# ── 2. World Cup match routes to NT ──────────────────────────────────────────

def test_world_cup_routes_nt():
    matches = [_mk_match(10, league="FIFA World Cup")]
    out = _run_audit(matches)
    row = out["sample_rows"][0]
    assert row["model_scope"] == "national_team"
    assert row["model_family"] == "national_team_v1"
    assert row["reason"] == "NT_COMPETITION_MATCHED"


# ── 3. Premier League routes to domestic_league_legacy ───────────────────────

def test_premier_league_routes_legacy():
    matches = [_mk_match(20, league="Premier League")]
    out = _run_audit(matches)
    row = out["sample_rows"][0]
    assert row["model_scope"] == "domestic_league"
    assert row["model_family"] == "domestic_league_legacy"


# ── 4. Champions League routes to continental_club ───────────────────────────

def test_champions_league_routes_continental():
    matches = [_mk_match(30, league="Champions League")]
    out = _run_audit(matches)
    row = out["sample_rows"][0]
    assert row["model_scope"] == "continental_club"
    assert row["model_family"] == "domestic_league_legacy"  # Phase 34: no separate club model


# ── 5. Unknown competition → domestic_league fallback (no block) ──────────────

def test_unknown_competition_fallback_in_audit():
    matches = [_mk_match(40, league="Some Unknown League")]
    out = _run_audit(matches)
    row = out["sample_rows"][0]
    assert row["model_scope"] == "domestic_league"
    assert row["reason"] == "DOMESTIC_LEAGUE_FALLBACK_UNKNOWN_COMPETITION"


# ── 6. No invariant violations: NT → NT model ─────────────────────────────────

def test_no_invariant_errors_nt():
    matches = [_mk_match(i, league="FIFA World Cup") for i in range(5)]
    out = _run_audit(matches)
    assert out["invariant_errors_count"] == 0


# ── 7. No invariant violations: league → league model ─────────────────────────

def test_no_invariant_errors_league():
    matches = [_mk_match(i, league="La Liga") for i in range(5)]
    out = _run_audit(matches)
    assert out["invariant_errors_count"] == 0


# ── 8. Mixed bag: no errors ────────────────────────────────────────────────────

def test_mixed_no_errors():
    matches = [
        _mk_match(1, league="FIFA World Cup"),
        _mk_match(2, league="Premier League"),
        _mk_match(3, league="Champions League"),
        _mk_match(4, league="Copa America"),
        _mk_match(5, league="Bundesliga"),
    ]
    out = _run_audit(matches)
    assert out["routing_error_count"] == 0
    assert out["invariant_errors_count"] == 0
    assert out["summary"]["national_team"] == 2
    assert out["summary"]["domestic_league"] == 2
    assert out["summary"]["continental_club"] == 1


# ── 9. JSON serializable ──────────────────────────────────────────────────────

def test_output_json_serializable():
    matches = [_mk_match(1, league="FIFA World Cup"),
               _mk_match(2, league="Bundesliga")]
    out = _run_audit(matches)
    json.loads(json.dumps(out, default=str))


# ── 10. No Prediction writes ──────────────────────────────────────────────────

def test_no_prediction_writes():
    import backend.tools.audit_model_scope_routing as mod
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", ".best_bet =", "Prediction("):
        assert banned not in src, f"banned: {banned}"


# ── 11. No Match.best_bet update ──────────────────────────────────────────────

def test_no_match_best_bet():
    import backend.tools.audit_model_scope_routing as mod
    src = inspect.getsource(mod)
    assert ".best_bet =" not in src


# ── 12. No LLM call ───────────────────────────────────────────────────────────

def test_no_llm():
    import backend.tools.audit_model_scope_routing as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "openai", "ollama", "llm_service"):
        assert banned not in src, f"banned: {banned}"


# ── 13. No calibration fitting ────────────────────────────────────────────────

def test_no_calibration():
    import backend.tools.audit_model_scope_routing as mod
    src = inspect.getsource(mod)
    for banned in ("fit_platt", "LogisticRegression", "calibration.fit"):
        assert banned not in src, f"banned: {banned}"


# ── 14. No auto bet ───────────────────────────────────────────────────────────

def test_no_auto_bet():
    import backend.tools.audit_model_scope_routing as mod
    src = inspect.getsource(mod)
    for banned in ("place_bet(", "auto_bet"):
        assert banned not in src, f"banned: {banned}"


# ── 15. production_write=False in output ─────────────────────────────────────

def test_production_write_false():
    out = _run_audit([_mk_match(1, league="Premier League")])
    assert out["production_write"] is False
    assert out["used_for_final_prediction"] is False


# ── 16. llm_guardrail present ─────────────────────────────────────────────────

def test_llm_guardrail():
    out = _run_audit([])
    assert out["llm_guardrail"]["uses_llm"] is False
    assert out["llm_guardrail"]["status"] == "OK_NO_LLM"


# ── 17. scope_provenance in NT tools ─────────────────────────────────────────

def test_scope_provenance_in_replay_tool():
    """replay_pit_safe_model_core output must have scope_provenance block."""
    import backend.tools.replay_pit_safe_model_core as mod
    src = inspect.getsource(mod)
    assert "scope_provenance" in src
    assert "national_team_v1" in src


def test_scope_provenance_in_candidate_report():
    """report_shadow_candidate_v1 output must have scope_provenance block."""
    import backend.tools.report_shadow_candidate_v1 as mod
    src = inspect.getsource(mod)
    assert "scope_provenance" in src


def test_scope_provenance_in_readiness_report():
    """report_model_production_readiness must have scope_provenance block."""
    import backend.tools.report_model_production_readiness as mod
    src = inspect.getsource(mod)
    assert "scope_provenance" in src


def test_scope_provenance_in_freeze_tool():
    """freeze_shadow_watchlist_snapshots must have scope_provenance block."""
    import backend.tools.freeze_shadow_watchlist_snapshots as mod
    src = inspect.getsource(mod)
    assert "scope_provenance" in src
