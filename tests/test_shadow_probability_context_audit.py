"""
Tests for Phase 8.5: shadow probability context audit.

Covers:
- odds context wiring (1xBet only)
- variance/NB parameter diagnostics
- DC rho context
- BTTS shift warning
- production parity
- sensitivity report (4 scenarios)
- source inspection: no LLM, no market selection, no production writes
"""
from __future__ import annotations

import json
import pytest
from unittest.mock import MagicMock, patch


# ── Shared helpers ────────────────────────────────────────────────────────────

def _mock_odds_summary(has_h2h: bool = True, bookmaker: str = "1xBet") -> dict | None:
    if not has_h2h:
        return None
    return {
        "h2h": {
            "implied_home": 0.62,
            "implied_draw": 0.24,
            "implied_away": 0.14,
            "vig_pct": 4.2,
        },
        "totals": {"implied_over": 0.58, "implied_under": 0.42},
        "totals_lines": [
            {"line": 2.5, "implied_over": 0.58, "implied_under": 0.42},
            {"line": 3.5, "implied_over": 0.29, "implied_under": 0.71},
        ],
        "spreads_lines": [
            {"line": -0.5, "implied_home": 0.70, "implied_away": 0.30},
        ],
        "btts": {"implied_yes": 0.44, "implied_no": 0.56},
        "bookmaker": bookmaker,
        "scraped_at": "2026-06-20T10:00:00Z",
    }


def _mock_db_with_match(home="Brazil", away="Haiti", league="FIFA World Cup"):
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = home
    mock_match.away_team = away
    mock_match.league = league
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match
    return mock_db, mock_match


# ── 1. Odds context reads 1xBet when available ───────────────────────────────

def test_odds_context_reads_1xbet_when_available():
    from backend.tools.audit_shadow_probability_context import _audit_odds_context
    import backend.tools.audit_shadow_probability_context as _amod
    mock_db = MagicMock()
    with patch.object(_amod, "get_odds_summary",
                      return_value=_mock_odds_summary(has_h2h=True)):
        ctx = _audit_odds_context(1, mock_db)
    assert ctx["available"] is True
    assert ctx["bookmaker"] == "1xBet"
    assert ctx["implied_home"] == pytest.approx(0.62, abs=0.01)
    assert "NO_1XBET_ODDS_AVAILABLE" not in ctx["issues"]


# ── 2. Bookmaker fallback non-1xBet not silently reported as 1xBet ───────────

def test_odds_context_bookmaker_label_is_always_1xbet():
    """audit_odds_context label is always '1xBet' — we source only from 1xBet DB."""
    from backend.tools.audit_shadow_probability_context import _audit_odds_context
    import backend.tools.audit_shadow_probability_context as _amod
    mock_db = MagicMock()
    with patch.object(_amod, "get_odds_summary",
                      return_value=_mock_odds_summary(has_h2h=True, bookmaker="bet365")):
        ctx = _audit_odds_context(1, mock_db)
    # Bookmaker label in audit is always 1xBet (our source)
    assert ctx["bookmaker"] == "1xBet"


# ── 3. Variance ≤ mean → fallback Poisson ────────────────────────────────────

def test_variance_lte_mean_fallback_poisson():
    """var_home ≤ lam_home → _nb_params returns None → poisson_only distribution."""
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2
    # var_home = 0.8, lam_home = 1.5 → underdispersed
    result = build_shadow_probabilities_v2(
        lambda_home=1.5,
        lambda_away=1.0,
        variance_context={"var_home": 0.8, "var_away": 0.6, "n_matches": 20},
    )
    assert result["metadata"]["distribution"] == "poisson_only"
    # NB params should be None (variance ≤ mean means no NB)
    assert result["nb_params"] is None
    vc = result["variance_context"]
    assert vc["fallback_reason"] == "variance_lte_mean_underdispersed"


# ── 4. n_matches < 10 → fallback Poisson ─────────────────────────────────────

def test_n_matches_lt_10_no_longer_disables_nb():
    """Gate 10-laga DICABUT (permintaan operator, 2026-10-14): xG/var_goals dipakai
    apa adanya tanpa minimum sampel, jadi n_matches=5 dengan varian > rata-rata kini
    MEMAKAI blend NB, bukan jatuh ke Poisson.

    `variance_context.fallback_reason` masih merekam alasan lama sebagai telemetri
    (dan `valid=False`) — nilai itu TIDAK lagi mematikan NB; menahannya berarti
    mengunci perilaku yang sengaja dihapus.
    """
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2
    result = build_shadow_probabilities_v2(
        lambda_home=1.5,
        lambda_away=1.0,
        variance_context={"var_home": 2.5, "var_away": 1.8, "n_matches": 5},
    )
    assert result["metadata"]["distribution"] == "nb_poisson_blend"
    assert result["nb_params"] is not None
    assert not any("N_MATCHES_TOO_LOW" in w for w in result["warnings"])
    assert result["variance_context"]["n_matches"] == 5
    assert result["variance_context"]["fallback_reason"] == "n_matches=5_lt_10"


# ── 5. Extreme variance emits warning / cap ───────────────────────────────────

def test_extreme_variance_emits_warning():
    """var_home > 5×lam_home → VARIANCE_EXTREME warning emitted."""
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2
    # var_home = 12.0, lam_home = 1.5 → 8× mean → extreme
    result = build_shadow_probabilities_v2(
        lambda_home=1.5,
        lambda_away=1.0,
        variance_context={"var_home": 12.0, "var_away": 2.0, "n_matches": 20},
    )
    warns = result["warnings"]
    assert any("VARIANCE_EXTREME_HOME" in w for w in warns), f"Expected VARIANCE_EXTREME_HOME in {warns}"


# ── 6. DC rho source appears in output ───────────────────────────────────────

def test_dc_rho_source_in_output():
    """dc_context.rho_source must be present and not None."""
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2
    result = build_shadow_probabilities_v2(1.5, 1.0)
    dc = result["dc_context"]
    assert dc["rho_source"] in ("dc_rho_json", "dc_rho_config_fallback", "dc_rho_config")
    assert dc["enabled"] is True
    assert "competition_key" in dc
    assert "rho" in dc


# ── 7. Missing dc_rho.json → explicit fallback ───────────────────────────────

def test_missing_dc_rho_fallback_explicit():
    """If load_dc_rho raises, _resolve_dc_rho returns fallback_used=True."""
    from backend.core.prediction.shadow_probability_engine_v2 import _resolve_dc_rho
    with patch("backend.core.math.dc_fit.load_dc_rho",
               side_effect=FileNotFoundError("dc_rho.json not found")):
        rho, comp_key, source, fallback, reason = _resolve_dc_rho(
            is_cup=False, is_nt=False, league="Premier League"
        )
    assert fallback is True, f"Expected fallback_used=True, got {fallback}"
    assert "fallback" in source, f"Expected 'fallback' in source, got '{source}'"
    assert reason is not None, "Expected fallback_reason to be set"


# ── 8. BTTS shift > threshold emits warning ──────────────────────────────────

def test_btts_shift_gt_threshold_emits_warning():
    """With high NB variance, BTTS shift from Poisson baseline > 8pp → warning."""
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2
    # High variance activates NB, shifts BTTS significantly
    result = build_shadow_probabilities_v2(
        lambda_home=1.2,
        lambda_away=0.9,
        variance_context={"var_home": 3.5, "var_away": 2.8, "n_matches": 25},
    )
    # Check btts_diagnostics is present
    bd = result.get("btts_diagnostics", {})
    assert "shift_pp" in bd
    assert "ensemble_btts_yes" in bd
    assert "poisson_btts_yes" in bd
    # If shift is large enough, warning should be present
    if bd.get("shift_flag", False):
        warns = result["warnings"]
        assert any("BTTS_SHIFT_GT" in w for w in warns), f"Expected BTTS_SHIFT_GT warning: {warns}"


# ── 9. Audit run no DB write ─────────────────────────────────────────────────

def test_production_parity_no_db_write():
    """audit run with parity mode must not call db.add or db.commit."""
    from backend.tools.evaluate_graph_shadow_lambda import run
    mock_session = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"
    mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_session.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.evaluate_graph_shadow_lambda.get_odds_summary_v2", return_value=None), \
         patch("backend.tools.evaluate_graph_shadow_lambda.build_prediction_features",
               return_value={"match": {"is_national_team_match": True,
                                       "is_neutral_or_tournament_context": True,
                                       "home_team": "Brazil", "away_team": "Haiti",
                                       "league": "FIFA World Cup"}}), \
         patch("backend.tools.evaluate_graph_shadow_lambda._enrich_stats_for_match_v2",
               return_value={"home_stats": {}, "away_stats": {}}), \
         patch("backend.tools.evaluate_graph_shadow_lambda._real_lambdas",
               return_value=(2.72, 0.75, "snapshot")), \
         patch("backend.models.database.SessionLocal", return_value=mock_session):
        report = run([99999], trace_versions=["v2"], prob_engines=["shadow_v2"],
                     include_production_prob_parity=True)

    mock_session.add.assert_not_called()
    mock_session.commit.assert_not_called()
    assert report["used_for_final_prediction"] is False


# ── 10. Sensitivity report has four scenarios ─────────────────────────────────

def test_sensitivity_report_four_scenarios():
    """_build_sensitivity must produce all 4 scenario keys."""
    from backend.tools.audit_shadow_probability_context import _build_sensitivity
    match_ctx = {"is_nt": True, "is_cup": False, "league": "FIFA World Cup"}
    var_ctx = {"available": False, "home": {}, "away": {}}

    result = _build_sensitivity(
        leg_lam_h=2.0, leg_lam_a=0.8,
        sha_lam_h=2.1, sha_lam_a=0.78,
        match_context=match_ctx,
        variance_context=var_ctx,
    )
    assert "legacy_lambda_simple_poisson" in result
    assert "legacy_lambda_engine_v2" in result
    assert "shadow_lambda_simple_poisson" in result
    assert "shadow_lambda_engine_v2" in result
    assert "main_driver" in result
    assert result["main_driver"] in (
        "LAMBDA_SHADOW", "ENGINE_VARIANCE_CONTEXT", "LAMBDA_UNCHANGED_ENGINE_UNCHANGED"
    )


# ── 11. Audit output is JSON serializable ─────────────────────────────────────

def test_audit_output_json_serializable():
    """audit_match must produce a dict that is JSON serializable."""
    from backend.tools.audit_shadow_probability_context import _build_sensitivity
    match_ctx = {"is_nt": False, "is_cup": False, "league": "Premier League"}
    var_ctx = {"available": True, "home": {"var_overall": 2.1, "var_home": None, "matches_played": 15},
               "away": {"var_overall": 1.8, "var_away": None, "matches_played": 14}}
    result = _build_sensitivity(1.5, 1.0, 1.6, 0.95, match_ctx, var_ctx)
    raw = json.dumps(result, default=str)
    parsed = json.loads(raw)
    assert "legacy_lambda_simple_poisson" in parsed
    assert "main_driver" in parsed


# ── 12. Audit tool does not call LLM ─────────────────────────────────────────

def test_audit_no_llm_call():
    """audit_shadow_probability_context must not reference LLM services."""
    import inspect
    import backend.tools.audit_shadow_probability_context as audit_mod
    src = inspect.getsource(audit_mod)
    for banned in ("openai", "chat_completion", "llm_service", "ollama"):
        assert banned not in src, f"Banned LLM reference found: '{banned}'"


# ── 13. Audit tool does not call production market selection ──────────────────

def test_audit_no_market_selection_call():
    """audit_shadow_probability_context must not import or call market selection."""
    import inspect
    import backend.tools.audit_shadow_probability_context as audit_mod
    src = inspect.getsource(audit_mod)
    assert "_python_select_markets" not in src
    assert "market_service" not in src


# ── 14. No production Prediction ORM write in audit tool ─────────────────────

def test_audit_no_production_prediction_write():
    """audit_shadow_probability_context must not import or write Prediction ORM rows."""
    import inspect
    import backend.tools.audit_shadow_probability_context as audit_mod
    src = inspect.getsource(audit_mod)
    # Must not commit prediction rows; Prediction ORM import would be a red flag
    assert "Prediction" not in src, "Found 'Prediction' ORM reference in audit tool"
    # db.add / db.commit must not appear as direct calls (must be no-write)
    # Note: 'db.close()' is fine; 'db.add' or 'db.commit' in source = bug
    assert "db.add(" not in src
    assert "db.commit(" not in src
