"""
Tests for shadow_market_selector_v2.py (Phase 9).

Shadow-only: validates edge gates, reliability gates, best-bet scoring,
bookmaker constraint, and hard invariants.
"""
from __future__ import annotations

import json
import pytest
from unittest.mock import MagicMock, patch


# ── Shared helpers ────────────────────────────────────────────────────────────

def _simple_probs(home=0.60, draw=0.25, away=0.15,
                  over_2_5=0.55, btts_yes=0.48) -> dict:
    """Minimal shadow_probs structure."""
    return {
        "engine": "shadow_probability_engine_v2",
        "used_for_final_prediction": False,
        "markets": {
            "1x2": {"home": home, "draw": draw, "away": away},
            "totals": {
                "over_1_5": 0.89, "under_1_5": 0.11,
                "over_2_5": over_2_5, "under_2_5": round(1 - over_2_5, 4),
                "over_3_5": 0.28, "under_3_5": 0.72,
            },
            "btts": {"yes": btts_yes, "no": round(1 - btts_yes, 4)},
            "ah_proxy": {
                "home_-0_5": round(home + draw * 0.5, 4),
                "away_+0_5": round(away + draw * 0.5, 4),
                "home_0":    round(home, 4),
                "away_0":    round(away, 4),
            },
        },
    }


def _odds_with_home_value(home_odds=1.45, draw_odds=4.00, away_odds=6.50,
                           ou_25_over=1.70, btts_yes_odds=2.10) -> dict:
    """1xBet odds where home is slightly below fair value (model has edge)."""
    imp_h = round(1 / home_odds, 4)
    imp_d = round(1 / draw_odds, 4)
    imp_a = round(1 / away_odds, 4)
    total = imp_h + imp_d + imp_a
    imp_h_dv = round(imp_h / total, 4)
    imp_d_dv = round(imp_d / total, 4)
    imp_a_dv = round(imp_a / total, 4)
    imp_over = round(1 / (ou_25_over * (1 + 0.04)), 4)  # de-vig approx
    return {
        "h2h": {
            "implied_home": imp_h_dv,
            "implied_draw": imp_d_dv,
            "implied_away": imp_a_dv,
            "home": home_odds,
            "draw": draw_odds,
            "away": away_odds,
        },
        "totals": {"implied_over": imp_over, "implied_under": round(1 - imp_over, 4), "line": 2.5},
        "totals_lines": [
            {"line": 2.5, "implied_over": imp_over, "implied_under": round(1 - imp_over, 4)},
            {"line": 3.5, "implied_over": 0.28, "implied_under": 0.72},
        ],
        "spreads_lines": [
            {"line": -0.5, "implied_home": 0.68, "implied_away": 0.32},
            {"line": 0.0,  "implied_home": 0.60, "implied_away": 0.40},
        ],
        "btts": {
            "implied_yes": round(1 / btts_yes_odds / (1 / btts_yes_odds + 1 / 1.60), 4),
            "implied_no":  round(1 / 1.60 / (1 / btts_yes_odds + 1 / 1.60), 4),
        },
    }


def _call(shadow_probs=None, odds_summary=None, match_context=None,
          reliability_context=None, selector_config=None):
    from backend.core.prediction.shadow_market_selector_v2 import select_shadow_markets_v2
    return select_shadow_markets_v2(
        shadow_probs=shadow_probs or _simple_probs(),
        odds_summary=odds_summary,
        match_context=match_context or {"is_nt": False, "is_cup": False, "league": "Premier League"},
        reliability_context=reliability_context,
        selector_config=selector_config,
    )


# ── 1. JSON serializable ─────────────────────────────────────────────────────

def test_output_json_serializable():
    result = _call(odds_summary=_odds_with_home_value())
    raw = json.dumps(result, default=str)
    parsed = json.loads(raw)
    assert parsed["selector"] == "shadow_market_selector_v2"
    assert "markets" in parsed


# ── 2. used_for_final_prediction always False ─────────────────────────────────

def test_used_for_final_prediction_false():
    result = _call()
    assert result["used_for_final_prediction"] is False
    assert result["production_write"] is False
    if result["best_shadow_bet"]:
        assert result["best_shadow_bet"]["used_for_final_prediction"] is False


# ── 3. Bookmaker must be 1xBet ────────────────────────────────────────────────

def test_bookmaker_is_1xbet():
    result = _call(odds_summary=_odds_with_home_value())
    assert result["bookmaker"] == "1xBet"


# ── 4. Negative edge market ineligible ───────────────────────────────────────

def test_negative_edge_market_ineligible():
    # Home model=0.40, implied=0.65 → edge=-0.25 → ineligible NEGATIVE_EDGE
    odds = _odds_with_home_value(home_odds=1.20)  # very short, high implied
    probs = _simple_probs(home=0.40)
    result = _call(shadow_probs=probs, odds_summary=odds)
    home_row = next((m for m in result["markets"] if m["market"] == "1X2_HOME"), None)
    assert home_row is not None
    assert home_row["eligible"] is False
    assert home_row["reason"] == "NEGATIVE_EDGE"


# ── 5. Positive edge below threshold ineligible ───────────────────────────────

def test_edge_below_threshold_ineligible():
    # Small positive edge (e.g. +0.02) below min_edge=0.05 → EDGE_BELOW_THRESHOLD
    # home model=0.62, implied≈0.61 → edge≈+0.01
    odds = {
        "h2h": {"implied_home": 0.61, "implied_draw": 0.23, "implied_away": 0.16,
                "home": 1.60, "draw": 4.00, "away": 5.50},
        "totals_lines": [], "spreads_lines": [], "btts": {},
    }
    probs = _simple_probs(home=0.62)
    result = _call(shadow_probs=probs, odds_summary=odds)
    home_row = next((m for m in result["markets"] if m["market"] == "1X2_HOME"), None)
    assert home_row is not None
    assert home_row["eligible"] is False
    assert home_row["reason"] in ("EDGE_BELOW_THRESHOLD", "PROB_BELOW_MIN")


# ── 6. Low reliability raises edge threshold ─────────────────────────────────

def test_low_reliability_raises_edge_threshold():
    # With LOW tier: haircut=+0.02 → effective min_edge = 0.05+0.02 = 0.07
    # edge=0.06 → eligible WITHOUT haircut but ineligible WITH
    odds = {
        "h2h": {"implied_home": 0.54, "implied_draw": 0.26, "implied_away": 0.20,
                "home": 1.80, "draw": 3.80, "away": 5.00},
        "totals_lines": [], "spreads_lines": [], "btts": {},
    }
    probs = _simple_probs(home=0.60)  # edge = 0.60 - 0.54 = +0.06
    result_high = _call(shadow_probs=probs, odds_summary=odds,
                        reliability_context={"team_stats_tier": "HIGH"})
    result_low  = _call(shadow_probs=probs, odds_summary=odds,
                        reliability_context={"team_stats_tier": "LOW"})

    home_high = next((m for m in result_high["markets"] if m["market"] == "1X2_HOME"), None)
    home_low  = next((m for m in result_low["markets"]  if m["market"] == "1X2_HOME"), None)
    assert home_high is not None and home_low is not None

    # HIGH tier: edge 0.06 ≥ min_edge 0.05 → eligible (or prob gate might still block)
    if home_high["eligible"]:
        # LOW tier: same edge 0.06 < 0.07 → LOW_RELIABILITY_EDGE_HAIRCUT
        assert home_low["eligible"] is False
        assert home_low["reason"] == "LOW_RELIABILITY_EDGE_HAIRCUT"
    # If both ineligible for other reason, check haircut was at least applied
    assert result_low["metadata"]["haircut_applied"] >= 0.02
    assert "RELIABILITY_LOW_EDGE_HAIRCUT_APPLIED" in result_low["warnings"]


# ── 7. Missing odds returns ODDS_NOT_AVAILABLE ─────────────────────────────────

def test_missing_odds_returns_odds_not_available():
    result = _call(odds_summary=None)
    assert "NO_1XBET_ODDS_AVAILABLE" in result["warnings"]
    # All markets should have ODDS_NOT_AVAILABLE (since no implied)
    mkt_reasons = {m["market"]: m["reason"] for m in result["markets"]}
    # 1x2, AH proxy, DC (derived from h2h) all should have NO_IMPLIED or ODDS_NOT_AVAILABLE
    home_r = mkt_reasons.get("1X2_HOME")
    assert home_r in ("ODDS_NOT_AVAILABLE", "MODEL_PROB_MISSING")


# ── 8. best_shadow_bet null if no eligible market ────────────────────────────

def test_best_shadow_bet_null_when_no_eligible():
    # No odds → all ODDS_NOT_AVAILABLE → no eligible
    result = _call(odds_summary=None)
    assert result["best_shadow_bet"] is None


# ── 9. Best shadow bet selected by score when multiple eligible ───────────────

def test_best_shadow_bet_by_score():
    # Build odds where multiple markets are eligible; best should have highest score
    odds = _odds_with_home_value(home_odds=1.60, draw_odds=4.0, away_odds=5.5,
                                 ou_25_over=1.80)
    probs = _simple_probs(home=0.68, over_2_5=0.62)
    result = _call(shadow_probs=probs, odds_summary=odds)
    eligible = [m for m in result["markets"] if m["eligible"]]
    if len(eligible) > 1:
        best = result["best_shadow_bet"]
        assert best is not None
        best_score = best["score"]
        for m in eligible:
            assert m.get("score", 0.0) <= best_score + 1e-9


# ── 10. confidence_label contains shadow_uncalibrated ────────────────────────

def test_confidence_label_contains_shadow_uncalibrated():
    odds = _odds_with_home_value(home_odds=1.70)
    probs = _simple_probs(home=0.68)
    result = _call(shadow_probs=probs, odds_summary=odds)
    if result["best_shadow_bet"]:
        label = result["best_shadow_bet"]["confidence_label"]
        assert "shadow_uncalibrated" in label, f"Expected shadow_uncalibrated in: {label}"


# ── 11. Selector does not call production market selection ────────────────────

def test_selector_no_production_market_selection():
    import inspect
    import backend.core.prediction.shadow_market_selector_v2 as sel_mod
    src = inspect.getsource(sel_mod)
    assert "_python_select_markets" not in src
    assert "market_service" not in src
    # No production Prediction write
    assert "db.add(" not in src
    assert "db.commit(" not in src


# ── 12. Selector does not write DB ───────────────────────────────────────────

def test_selector_no_db_write():
    mock_session = MagicMock()
    with patch("backend.models.database.SessionLocal", return_value=mock_session):
        _call(odds_summary=_odds_with_home_value())
    mock_session.add.assert_not_called()
    mock_session.commit.assert_not_called()


# ── 13. Selector does not call LLM ───────────────────────────────────────────

def test_selector_no_llm():
    import inspect
    import backend.core.prediction.shadow_market_selector_v2 as sel_mod
    src = inspect.getsource(sel_mod)
    for banned in ("openai", "chat_completion", "llm_service", "ollama"):
        assert banned not in src, f"Banned LLM ref: '{banned}'"


# ── 14. Double chance uses coherent probabilities ─────────────────────────────

def test_dc_coherent_with_1x2():
    """DC probs must be sum of two 1x2 outcomes (coherent)."""
    probs = _simple_probs(home=0.60, draw=0.25, away=0.15)
    odds = _odds_with_home_value()
    result = _call(shadow_probs=probs, odds_summary=odds)
    dc_1x = next((m for m in result["markets"] if m["market"] == "DC_1X"), None)
    dc_x2 = next((m for m in result["markets"] if m["market"] == "DC_X2"), None)
    dc_12 = next((m for m in result["markets"] if m["market"] == "DC_12"), None)
    assert dc_1x is not None
    # DC_1X model_prob should be home+draw = 0.85
    if dc_1x.get("model_prob") is not None:
        assert abs(dc_1x["model_prob"] - (0.60 + 0.25)) < 0.01
    if dc_x2 and dc_x2.get("model_prob") is not None:
        assert abs(dc_x2["model_prob"] - (0.25 + 0.15)) < 0.01
    if dc_12 and dc_12.get("model_prob") is not None:
        assert abs(dc_12["model_prob"] - (0.60 + 0.15)) < 0.01


# ── 15. Reason codes are stable strings ──────────────────────────────────────

def test_reason_codes_stable():
    """All reason codes must be one of the expected values."""
    known_reasons = {
        "ELIGIBLE", "NEGATIVE_EDGE", "EDGE_BELOW_THRESHOLD", "PROB_BELOW_MIN",
        "ODDS_NOT_AVAILABLE", "MODEL_PROB_MISSING", "LOW_RELIABILITY_EDGE_HAIRCUT",
        "RAW_ODDS_NOT_BOUND",
    }
    result = _call(odds_summary=_odds_with_home_value())
    for m in result["markets"]:
        assert m["reason"] in known_reasons, (
            f"Unknown reason '{m['reason']}' for market {m['market']}"
        )
