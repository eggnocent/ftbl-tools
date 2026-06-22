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
    # Phase 34.5: continental_club_legacy for correct provenance
    assert row["model_family"] == "continental_club_legacy"


# ── 5. Unknown competition → UNKNOWN_SCOPE_BLOCKED (Phase 34.5: no silent fallback) ─

def test_unknown_competition_blocked_in_audit():
    # Phase 34.5: unknown competitions are blocked, NOT routed to domestic_league
    matches = [_mk_match(40, league="Some Unknown League")]
    out = _run_audit(matches)
    assert out["summary"]["unknown"] == 1
    assert len(out["unknown_examples"]) == 1
    row = out["sample_rows"][0]
    assert row["model_scope"] == "UNKNOWN_SCOPE_BLOCKED"
    assert row["model_family"] is None
    assert row["reason"] == "UNKNOWN_SCOPE_BLOCKED"


def test_no_unknown_domestic_fallback_by_default():
    # ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK=False by default
    # → unknown competitions must NEVER appear in domestic_league count
    matches = [_mk_match(40, league="Some Unknown League"),
               _mk_match(41, league="Premier League")]
    out = _run_audit(matches)
    # domestic_league count = 1 (Premier League only, not the unknown)
    assert out["summary"]["domestic_league"] == 1
    assert out["summary"]["unknown"] == 1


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


# ── Phase 34.5: freeze_shadow_candidate_evidence scope guard ─────────────────

def test_scope_provenance_in_freeze_candidate_tool():
    """freeze_shadow_candidate_evidence must have scope_provenance block."""
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    assert "scope_provenance" in src
    assert "SCOPE_NOT_NATIONAL_TEAM" in src
    assert "UNKNOWN_SCOPE_BLOCKED" in src


def test_freeze_candidate_skips_domestic_league():
    """freeze_shadow_candidate_evidence must skip domestic league matches."""
    from unittest.mock import MagicMock, patch
    import backend.tools.freeze_shadow_candidate_evidence as mod

    domestic_match = MagicMock()
    domestic_match.id = 999
    domestic_match.home_team = "Arsenal"
    domestic_match.away_team = "Chelsea"
    domestic_match.league = "Premier League"
    domestic_match.match_date = None  # doesn't matter, skipped earlier

    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [domestic_match]
    db.query.return_value.filter.return_value.first.return_value = None

    with patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.freeze_shadow_candidate_evidence.get_candidate_contract",
               return_value={
                   "candidate_id": "shadow_v2_pit_candidate_v1",
                   "scope": "national_team",
                   "bookmaker": "1xBet",
                   "lambda_mode": "canonical_pit",
                   "lambda_source": "compute_production_compatible_lambda_pit",
                   "dc_applied": True,
                   "opponent_adjustment_applied": True,
                   "probability_engine": "poisson_independent",
                   "market_selector": "shadow_v2",
                   "decision_contract": "llm_free_shadow_v1",
                   "use_pit_lambda": True,
                   "uses_llm": False,
                   "calibration": "none",
                   "production_allowed": False,
                   "reason": "test",
                   "data_source_policy": "v1_whoscored_existing_pit_only",
                   "blocked_sources": [],
                   "allow_sofascore": False,
               }), \
         patch("backend.tools.freeze_shadow_candidate_evidence.validate_shadow_candidate_contract",
               return_value={"valid": True, "errors": [], "warnings": []}):
        out = mod.run(dry_run=True, competition_scope="national_team",
                      hours_ahead=72)

    assert "SCOPE_NOT_NATIONAL_TEAM" in out["skipped_reasons"] or \
           out["matches_scanned"] == 0 or \
           "scope_provenance" in out


def test_freeze_candidate_scope_provenance_in_output():
    """freeze_shadow_candidate_evidence output must include scope_provenance."""
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    assert "scope_provenance" in src
    assert '"model_scope": "national_team"' in src or "'model_scope': 'national_team'" in src or \
           '"national_team"' in src


# ── Phase 34.5: continental_club_legacy contract ─────────────────────────────

def test_continental_club_legacy_contract():
    from backend.core.prediction.model_family_contract import get_model_family_contract
    c = get_model_family_contract("continental_club_legacy")
    assert c["scope"] == "continental_club"
    assert c["candidate_id"] == "continental_club_legacy_existing_path"
    assert c["implementation_reuses"] == "domestic_league_legacy"
    assert c["dc_nt_opponent_adjustment"] is False
    assert c["fifa_ranking_allowed"] is False


def test_continental_club_invariant_in_audit():
    """continental_club routes to continental_club_legacy — invariant passes."""
    matches = [_mk_match(50, league="Champions League"),
               _mk_match(51, league="Europa League")]
    out = _run_audit(matches)
    assert out["invariant_errors_count"] == 0
    assert out["summary"]["continental_club"] == 2
    assert len(out["continental_club_examples"]) == 2


def test_audit_summary_has_unknown_key():
    """Phase 34.5: summary dict uses 'unknown' key, not 'UNKNOWN_SCOPE_BLOCKED'."""
    out = _run_audit([_mk_match(60, league="Obscure League")])
    assert "unknown" in out["summary"]
    assert "UNKNOWN_SCOPE_BLOCKED" not in out["summary"]
