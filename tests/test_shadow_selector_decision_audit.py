"""
Tests for audit_shadow_selector_decisions.py (Phase 9.5).

14 tests validating decision audit output, guardrails, and stability.
"""
from __future__ import annotations

import json
import pytest
from unittest.mock import MagicMock, patch


# ── Shared mock factories ─────────────────────────────────────────────────────

def _mock_selector_result(eligible_market_id="UNDER_2_5", eligible=True, warnings=None):
    """Minimal shadow_selector_v2 result."""
    m_under = {
        "market": "UNDER_2_5", "market_type": "TOTALS", "label": "Under 2.5",
        "model_prob": 0.604, "implied_prob": 0.488, "edge": 0.116,
        "effective_min_edge": 0.04,
        "raw_odds": 3.3, "quote_bound": True,
        "raw_implied_prob": round(1/3.3, 4), "devig_implied_prob": 0.488,
        "eligible": eligible, "reason": "ELIGIBLE" if eligible else "EDGE_BELOW_THRESHOLD",
    }
    m_over = {
        "market": "OVER_2_5", "market_type": "TOTALS", "label": "Over 2.5",
        "model_prob": 0.396, "implied_prob": 0.512, "edge": -0.116,
        "effective_min_edge": 0.04, "odds": None,
        "eligible": False, "reason": "NEGATIVE_EDGE",
    }
    m_home = {
        "market": "1X2_HOME", "market_type": "1X2", "label": "1X2 Home",
        "model_prob": 0.18, "implied_prob": 0.096, "edge": 0.084,
        "effective_min_edge": 0.05, "odds": 5.20,
        "eligible": False, "reason": "PROB_BELOW_MIN",
    }
    bb = {
        "market": "UNDER_2_5", "market_type": "TOTALS",
        "model_prob": 0.604, "implied_prob": 0.488, "edge": 0.116,
        "devig_implied_prob": 0.488, "raw_implied_prob": round(1/3.3, 4),
        "score": 0.0666,
        "raw_odds": 3.3, "quote_bound": True, "odds_snapshot_at": "2026-06-19T23:56:37",
        "confidence_label": "shadow_uncalibrated_medium",
        "used_for_final_prediction": False,
    } if eligible else None
    return {
        "selector": "shadow_market_selector_v2",
        "used_for_final_prediction": False,
        "production_write": False,
        "bookmaker": "1xBet",
        "markets": [m_under, m_over, m_home],
        "eligible_count": 1 if eligible else 0,
        "best_shadow_bet": bb,
        "ineligible_reasons": {"NEGATIVE_EDGE": 1, "PROB_BELOW_MIN": 1} if eligible else {"EDGE_BELOW_THRESHOLD": 3},
        "warnings": warnings or [],
        "metadata": {
            "edge_threshold": {"TOTALS": 0.04, "1X2": 0.05, "BTTS": 0.04, "AH_PROXY": 0.05, "DC": 0.03},
            "min_probability": {"TOTALS": 0.52, "1X2": 0.35, "BTTS": 0.52, "AH_PROXY": 0.52, "DC": 0.65},
            "reliability_tier": "MEDIUM",
            "reliability_mult": 0.85,
            "haircut_applied": 0.0,
            "calibration_applied": False,
            "reason": "SHADOW_ONLY_UNCALIBRATED",
        },
    }


def _mock_shadow_lambda_detail():
    return {
        "engine": "shadow_probability_engine_v2",
        "used_for_final_prediction": False,
        "production_write": False,
        "lambda": {"home": 0.688, "away": 1.622},
        "markets": {
            "1x2": {"home": 0.180, "draw": 0.229, "away": 0.591},
            "totals": {"over_2_5": 0.396, "under_2_5": 0.604, "over_1_5": 0.618, "under_1_5": 0.382},
            "btts": {"yes": 0.326, "no": 0.674},
            "ah_proxy": {"home_-0_5": 0.18, "away_+0_5": 0.82, "home_0": 0.29, "away_0": 0.71},
        },
        "variance_context": {
            "available": True, "var_home": 1.248, "var_away": 2.58,
            "home_mean": 0.688, "away_mean": 1.622, "n_matches": 21,
            "source": "TeamStats.var_goals_overall", "valid": True, "fallback_reason": None,
        },
        "nb_params": {"home_r": 0.845, "home_p": 0.551, "away_r": 2.746, "away_p": 0.629},
        "dc_context": {
            "enabled": True, "rho": 0.11, "rho_source": "dc_rho_config",
            "competition_key": "nt", "fallback_used": False, "fallback_reason": None,
        },
        "btts_diagnostics": {
            "ensemble_btts_yes": 0.326, "poisson_btts_yes": 0.399,
            "shift_pp": 7.3, "shift_flag": False,
        },
        "metadata": {"rho_source": "dc_rho_config"},
        "warnings": [],
    }


def _mock_sim_result(match_id=15789, fixture="Uzbekistan vs Colombia",
                     eligible=True, odds_available=True, selector_warnings=None):
    """Full simulate_match-style result dict."""
    sel = _mock_selector_result(eligible=eligible, warnings=selector_warnings or [])
    return {
        "match_id": match_id,
        "fixture": fixture,
        "league": "FIFA World Cup",
        "bookmaker": "1xBet",
        "odds_available": odds_available,
        "engine": "shadow_probability_engine_v2",
        "prob_engine": "shadow_v2",
        "prob_engine_detail": {
            "engine": "shadow_probability_engine_v2",
            "legacy_lambda": _mock_shadow_lambda_detail(),
            "shadow_lambda": _mock_shadow_lambda_detail(),
        },
        "used_for_final_prediction": False,
        "not_used_for_market_selection": True,
        "lambda_source": "legacy_prediction_pipeline",
        "lambda_warnings": [],
        "trace_versions_run": ["v2"],
        "legacy": {"lambda": {"home": 0.720, "away": 1.590}},
        "graph_shadow_v1": None,
        "graph_shadow_v2": {
            "lambda": {"home": 0.688, "away": 1.622},
            "delta_home_pct": -4.4,
            "delta_away_pct": 2.0,
            "top_contributor": "fifa_ranking_v2",
            "hard_cap_applied": False,
        },
        "markets": {},
        "v2_component_detail": {
            "team_strength_v2": {"reliability": "MEDIUM", "source": "TeamStats"},
            "fifa_ranking_v2": {"delta_home": -0.03, "delta_away": 0.02},
        },
        "guardrails": {},
        "decision_delta": {"changed_best_side_1x2": False},
        "implied_odds_summary": {},
        "shadow_selector_v2": sel,
        "shadow_selector_comparison": {
            "legacy_best_bet": None,
            "shadow_best_bet": "UNDER_2_5" if eligible else None,
            "same_market": False,
            "decision_delta": "SHADOW_BET_LEGACY_NO_BET" if eligible else "BOTH_NO_BET",
        },
    }


def _run_audit(sim_results: list[dict]) -> dict:
    """Run _audit_match directly (no DB, no network)."""
    from backend.tools.audit_shadow_selector_decisions import _audit_match
    return _audit_match(sim_results[0]) if len(sim_results) == 1 else {
        "audits": [_audit_match(r) for r in sim_results]
    }


# ── 1. Audit output JSON serializable ────────────────────────────────────────

def test_audit_output_json_serializable():
    from backend.tools.audit_shadow_selector_decisions import _audit_match
    result = _audit_match(_mock_sim_result())
    raw = json.dumps(result, default=str)
    parsed = json.loads(raw)
    assert parsed["match_id"] == 15789
    assert "best_shadow_bet" in parsed
    assert "all_markets" in parsed
    assert "rejected_markets" in parsed


# ── 2. Eligible market includes required fields ────────────────────────────────

def test_eligible_market_has_required_fields():
    from backend.tools.audit_shadow_selector_decisions import _audit_match
    result = _audit_match(_mock_sim_result(eligible=True))
    bb = result["best_shadow_bet"]
    assert bb is not None
    required = [
        "market", "model_prob", "implied_prob", "edge", "raw_odds",
        "quote_bound", "devig_implied_prob", "raw_implied_prob",
        "devig_method", "bookmaker", "odds_snapshot_at",
        "line", "side", "market_source",
        "prob_engine", "trace_version", "selector_threshold",
        "final_required_edge", "reliability_multiplier",
        "score", "confidence_label", "calibration_applied", "reason_passed",
    ]
    for f in required:
        assert f in bb, f"Missing field: {f}"


# ── 3. Rejected markets include stable reason codes ────────────────────────────

def test_rejected_markets_stable_reason_codes():
    from backend.tools.audit_shadow_selector_decisions import _audit_match, _KNOWN_REASONS
    result = _audit_match(_mock_sim_result(eligible=True))
    for m in result["rejected_markets"]:
        assert m["reason"] in _KNOWN_REASONS, f"Unknown reason: {m['reason']}"


# ── 4. Totals pair sanity check ───────────────────────────────────────────────

def test_totals_pair_sanity_consistent():
    from backend.tools.audit_shadow_selector_decisions import _totals_sanity
    # Consistent O/U pair summing to 1.0
    markets = [
        {"market": "OVER_2_5", "market_type": "TOTALS",
         "model_prob": 0.40, "implied_prob": 0.51, "edge": -0.11, "eligible": False},
        {"market": "UNDER_2_5", "market_type": "TOTALS",
         "model_prob": 0.60, "implied_prob": 0.49, "edge": 0.11, "eligible": True},
    ]
    warns = _totals_sanity(markets)
    # Should have no TOTALS_IMPLIED_INCONSISTENT (sum ≈ 1.0)
    assert not any("INCONSISTENT" in w for w in warns)


def test_totals_pair_sanity_inconsistent():
    from backend.tools.audit_shadow_selector_decisions import _totals_sanity
    # Sum ≠ 1.0 → warn
    markets = [
        {"market": "OVER_2_5", "market_type": "TOTALS",
         "model_prob": 0.40, "implied_prob": 0.60, "edge": -0.20, "eligible": False},
        {"market": "UNDER_2_5", "market_type": "TOTALS",
         "model_prob": 0.60, "implied_prob": 0.50, "edge": 0.10, "eligible": True},
    ]
    warns = _totals_sanity(markets)
    assert any("INCONSISTENT" in w or "PAIR_MISSING" in w for w in warns)


# ── 5. Reliability adjustment appears in output ───────────────────────────────

def test_reliability_adjustment_in_output():
    from backend.tools.audit_shadow_selector_decisions import _audit_match
    sel = _mock_selector_result(eligible=True, warnings=["RELIABILITY_LOW_EDGE_HAIRCUT_APPLIED"])
    sel["metadata"]["haircut_applied"] = 0.02
    sel["metadata"]["reliability_tier"] = "LOW"
    sim = _mock_sim_result()
    sim["shadow_selector_v2"] = sel
    result = _audit_match(sim)
    rc = result["reliability_context"]
    assert rc["haircut_applied"] == 0.02
    rg = result.get("reliability_gates") or {}
    for k, v in rg.items():
        if v.get("reliability_adjustment") is not None:
            assert v["reliability_adjustment"] >= 0.0
            break


# ── 6. Missing odds match does not crash ──────────────────────────────────────

def test_missing_odds_no_crash():
    from backend.tools.audit_shadow_selector_decisions import _audit_match
    sel = _mock_selector_result(eligible=False, warnings=["NO_1XBET_ODDS_AVAILABLE"])
    sim = _mock_sim_result(odds_available=False)
    sim["shadow_selector_v2"] = sel
    result = _audit_match(sim)
    assert result["best_shadow_bet"] is None
    assert "NO_1XBET_ODDS_AVAILABLE" in result["warnings"] or \
           any("NO_1XBET" in str(w) for w in result["warnings"])


# ── 7. Bookmaker is always 1xBet ──────────────────────────────────────────────

def test_bookmaker_always_1xbet():
    from backend.tools.audit_shadow_selector_decisions import _audit_match
    result = _audit_match(_mock_sim_result(eligible=True))
    assert result["guardrails"]["bookmaker"] == "1xBet"
    bb = result["best_shadow_bet"]
    if bb:
        assert bb["bookmaker"] == "1xBet"


# ── 8. Confidence label includes shadow_uncalibrated ─────────────────────────

def test_confidence_label_shadow_uncalibrated():
    from backend.tools.audit_shadow_selector_decisions import _audit_match
    result = _audit_match(_mock_sim_result(eligible=True))
    bb = result["best_shadow_bet"]
    assert bb is not None
    assert "shadow_uncalibrated" in bb["confidence_label"]


# ── 9. No production DB writes ────────────────────────────────────────────────

def test_no_production_db_writes():
    mock_session = MagicMock()
    with patch("backend.models.database.SessionLocal", return_value=mock_session):
        from backend.tools.audit_shadow_selector_decisions import _audit_match
        _audit_match(_mock_sim_result(eligible=True))
    mock_session.add.assert_not_called()
    mock_session.commit.assert_not_called()


# ── 10. No LLM call ───────────────────────────────────────────────────────────

def test_no_llm_call():
    import inspect
    import backend.tools.audit_shadow_selector_decisions as mod
    src = inspect.getsource(mod)
    for banned in ("openai", "chat_completion", "llm_service", "ollama"):
        assert banned not in src, f"Banned LLM ref: {banned!r}"


# ── 11. No market_service call ────────────────────────────────────────────────

def test_no_market_service_call():
    import inspect
    import backend.tools.audit_shadow_selector_decisions as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets" not in src
    assert "market_service" not in src


# ── 12. No Prediction row writes ──────────────────────────────────────────────

def test_no_prediction_row_writes():
    import inspect
    import backend.tools.audit_shadow_selector_decisions as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "session.add(" not in src
    assert "db.commit(" not in src


# ── 13. Selector does not mutate Match.best_bet ───────────────────────────────

def test_does_not_mutate_match_best_bet():
    """Audit function must not import or call any best_bet write path."""
    import inspect
    import backend.tools.audit_shadow_selector_decisions as mod
    src = inspect.getsource(mod)
    assert "Match.best_bet" not in src
    assert ".best_bet =" not in src


# ── 14. Invalid flags error clearly ──────────────────────────────────────────

def test_invalid_prob_engine_raises():
    from backend.tools.audit_shadow_selector_decisions import run as audit_run
    with pytest.raises(ValueError, match="prob_engine"):
        audit_run(
            match_ids=[12345],
            prob_engine="simple_poisson_v1",
            selector="shadow_v2",
        )


def test_invalid_selector_raises():
    from backend.tools.audit_shadow_selector_decisions import run as audit_run
    with pytest.raises(ValueError, match="selector"):
        audit_run(
            match_ids=[12345],
            prob_engine="shadow_v2",
            selector="none",
        )
