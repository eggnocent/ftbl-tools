"""
Tests for shadow_probability_engine_v2.py (Phase 8).

Shadow-only — never used for final prediction.
Validates: probability sanity, output structure, fallback behavior,
DC/NB optional, no DB writes, no LLM calls.
"""
from __future__ import annotations

import json
import pytest
from unittest.mock import MagicMock, patch


# ── Helper ────────────────────────────────────────────────────────────────────

def _build(lam_h=1.5, lam_a=1.0, match_context=None, variance_context=None,
           dc_context=None, market_lines=None):
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2
    return build_shadow_probabilities_v2(
        lambda_home=lam_h,
        lambda_away=lam_a,
        match_context=match_context,
        variance_context=variance_context,
        dc_context=dc_context,
        market_lines=market_lines,
    )


_TOL = 0.015  # sum-to-1 tolerance (matrix truncation)


# ── 1. JSON serializable ─────────────────────────────────────────────────────

def test_output_json_serializable():
    result = _build(1.8, 0.9)
    json_str = json.dumps(result, default=str)
    assert json_str
    parsed = json.loads(json_str)
    assert parsed["engine"] == "shadow_probability_engine_v2"


# ── 2. 1x2 sums to 1 ─────────────────────────────────────────────────────────

def test_1x2_sums_to_one():
    result = _build(2.0, 0.8)
    mkts = result["markets"]["1x2"]
    total = mkts["home"] + mkts["draw"] + mkts["away"]
    assert abs(total - 1.0) < _TOL, f"1x2 sum={total}"


# ── 3. Totals over+under sums to 1 per line ───────────────────────────────────

def test_totals_over_under_sum_to_one():
    result = _build(1.5, 1.0, market_lines={"ou_lines": [1.5, 2.5, 3.5]})
    totals = result["markets"]["totals"]
    for line in ["1_5", "2_5", "3_5"]:
        over  = totals.get(f"over_{line}")
        under = totals.get(f"under_{line}")
        if over is not None and under is not None:
            assert abs(over + under - 1.0) < _TOL, f"O/U {line}: {over}+{under}≠1"


# ── 4. BTTS yes+no sums to 1 ─────────────────────────────────────────────────

def test_btts_sums_to_one():
    result = _build(1.4, 1.2)
    btts = result["markets"]["btts"]
    assert abs(btts["yes"] + btts["no"] - 1.0) < _TOL


# ── 5. No negative probabilities ─────────────────────────────────────────────

def test_no_negative_probabilities():
    result = _build(2.5, 0.5)
    mkts = result["markets"]
    for k, v in mkts["1x2"].items():
        assert v >= 0.0, f"1x2.{k}={v} is negative"
    for k, v in mkts["totals"].items():
        assert v >= 0.0, f"totals.{k}={v} is negative"
    for k, v in mkts["btts"].items():
        assert v >= 0.0, f"btts.{k}={v} is negative"


# ── 6. No probability above 1 ────────────────────────────────────────────────

def test_no_probability_above_one():
    result = _build(0.3, 3.0)
    mkts = result["markets"]
    for k, v in mkts["1x2"].items():
        assert v <= 1.0 + _TOL, f"1x2.{k}={v} > 1"
    for k, v in mkts["totals"].items():
        assert v <= 1.0 + _TOL, f"totals.{k}={v} > 1"
    for k, v in mkts["btts"].items():
        assert v <= 1.0 + _TOL, f"btts.{k}={v} > 1"


# ── 7. used_for_final_prediction is always False ──────────────────────────────

def test_used_for_final_prediction_false():
    result = _build(1.5, 1.0)
    assert result["used_for_final_prediction"] is False
    assert result["production_write"] is False


# ── 8. No DB writes ───────────────────────────────────────────────────────────

def test_no_db_writes():
    """build_shadow_probabilities_v2 must not touch SessionLocal or any DB session."""
    mock_session = MagicMock()
    # Patch SessionLocal at DB level — if called, test fails
    with patch("backend.models.database.SessionLocal", return_value=mock_session):
        result = _build(1.5, 1.0)
    mock_session.add.assert_not_called()
    mock_session.commit.assert_not_called()
    assert result["used_for_final_prediction"] is False


# ── 9. Fallback to Poisson if NB variance missing ─────────────────────────────

def test_fallback_poisson_when_no_variance():
    result = _build(1.5, 1.0, variance_context=None)
    meta = result["metadata"]
    assert meta["distribution"] == "poisson_only"
    assert meta["fallback"] == "nb_unavailable_poisson_fallback"
    assert "NO_VARIANCE_CONTEXT_NB_FALLBACK_POISSON" in result["warnings"]


# ── 10. NB activated when variance provided ───────────────────────────────────

def test_nb_activated_when_variance_provided():
    """With var_home/var_away > mean, NB should be used (overdispersed)."""
    result = _build(
        1.5, 1.0,
        variance_context={"var_home": 2.5, "var_away": 1.8, "n_matches": 20},
    )
    meta = result["metadata"]
    assert meta["distribution"] == "nb_poisson_blend", f"Got {meta['distribution']}"
    assert meta["fallback"] is None
    # Sanity: no NO_VARIANCE warning
    assert "NO_VARIANCE_CONTEXT_NB_FALLBACK_POISSON" not in result["warnings"]


# ── 11. DC correction field present in metadata ───────────────────────────────

def test_dc_correction_metadata():
    result = _build(1.5, 1.0)
    meta = result["metadata"]
    assert meta["correction"] == "dixon_coles"
    assert meta["matrix_size"] == "7x7"
    assert "truncation_mass" in meta
    assert "matrix_sum_before_normalization" in meta
    assert meta["normalized"] is True


# ── 12. Calibration shell present ────────────────────────────────────────────

def test_calibration_shell_present():
    result = _build(1.5, 1.0)
    cal = result["metadata"]["calibration"]
    assert cal["applied"] is False
    assert cal["reason"] == "NO_VALIDATED_FORWARD_SAMPLE_YET"
    assert "platt" in cal["future_supported"]
    assert "isotonic" in cal["future_supported"]


# ── 13. Engine does not call LLM ─────────────────────────────────────────────

def test_engine_does_not_call_llm():
    import inspect
    import backend.core.prediction.shadow_probability_engine_v2 as eng
    src = inspect.getsource(eng)
    for banned in ("openai", "chat_completion", "llm_service",
                   "ollama", "market_service", "_python_select_markets"):
        assert banned not in src, f"Banned LLM/market reference found: '{banned}'"


# ── 14. Engine does not call production market selection ──────────────────────

def test_engine_does_not_call_market_selection():
    import inspect
    import backend.core.prediction.shadow_probability_engine_v2 as eng
    src = inspect.getsource(eng)
    assert "_python_select_markets" not in src
    assert "market_service" not in src
    assert "Prediction" not in src  # no ORM writes


# ── 15. Output consumed correctly by simulate_graph_shadow_markets ────────────

def test_output_compatible_with_simulate_v2_engine():
    """simulate_match with prob_engine=shadow_v2 must produce valid market rows."""
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"
    mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    def _mock_gf():
        return {
            "match": {"is_national_team_match": True, "is_neutral_or_tournament_context": True},
            "team_strength": {"home": {}, "away": {}},
            "team_stats_condition": {
                "home": {"selected_condition": "neutral_blend", "apps_available_venue": None},
                "away": {"selected_condition": "neutral_blend", "apps_available_venue": None},
            },
            "national_team_context": {
                "is_national_team_match": True,
                "home_fifa_rank": 6,
                "away_fifa_rank": 83,
                "fifa_rank_gap": -77,
            },
            "manager_context": {
                "home": {"manager_name": None, "profile_available": False},
                "away": {"manager_name": None, "profile_available": False},
            },
            "player_context": {"prediction_stats": {
                "shadow_allowed": True, "production_allowed": False,
                "joined_season_stats": 0, "provider_exact_coverage": 0.0,
                "heuristic_coverage": 0.0,
            }},
        }

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary", return_value=None), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
               return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mock_trace, \
         patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
               return_value={"home_stats": {}, "away_stats": {}}):
        mock_trace.return_value = {
            "graph_shadow": {"lambda_home": 1.55, "lambda_away": 0.70},
            "delta": {"home_pct": 0.05, "away_pct": -0.07},
            "components": [],
            "warnings": [],
        }
        result = simulate_match(
            mock_db, 99999,
            materialized={"legacy_lambda": {"home": 1.5, "away": 0.75},
                          "legacy_lambda_source": "test"},
            trace_versions=["v1"],
            prob_engine="shadow_v2",
        )

    assert result["used_for_final_prediction"] is False
    assert result["not_used_for_market_selection"] is True
    assert result["engine"] == "shadow_probability_engine_v2"
    assert result["prob_engine"] == "shadow_probability_engine_v2"
    # Markets must exist and be plausible
    mkts = result.get("markets", {})
    assert "1x2_home" in mkts
    assert "over_2_5" in mkts
    assert "btts_yes" in mkts
    leg = mkts["1x2_home"].get("legacy", {})
    sha = mkts["1x2_home"].get("shadow", {})
    assert leg.get("prob") is not None
    assert sha.get("prob") is not None
    assert 0.0 <= leg["prob"] <= 1.0
    assert 0.0 <= sha["prob"] <= 1.0
