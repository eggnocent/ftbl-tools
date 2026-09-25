"""Safety regressions closed by the final DeepSeek architecture audit."""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest


def _python_contract() -> dict:
    return {
        "1x2": {"prediction": "Home", "home_prob": .52, "draw_prob": .26, "away_prob": .22, "fair_odds": 1.92},
        "asian_handicap": {"side": "Home", "line": -.5, "expected_value": .03},
        "over_under": {"prediction": "Over", "line": 2.5, "expected_value": .02},
        "btts": {"prediction": "Yes", "expected_value": .01},
        "eu_handicap": {"side": "Home", "line": -1.0, "expected_value": .01},
        "double_chance": {"prediction": "Home or Draw", "expected_value": .01},
        "best_bet": {"market": "asian_handicap", "selection": "Home -0.5", "stake": 1.0},
    }


@pytest.mark.parametrize("status", [
    "PROVIDER_RETRY_EXHAUSTED", "SCHEMA_INVALID", "CIRCUIT_OPEN",
    "LLM_GLOBAL_BUDGET_EXHAUSTED", "LLM_DEADLINE_EXCEEDED", "PROVIDER_FAILED",
])
def test_llm_failure_keeps_full_shadow_economic_contract(monkeypatch, status):
    from backend.services import llm_service
    from backend.core.llm_runtime_policy import LLMDeferredError

    baseline = _python_contract()

    def fake_react(*, use_llm_turn1, **_kwargs):
        if use_llm_turn1:
            raise LLMDeferredError(status, "simulated")
        return baseline, {"turn1": "", "turn2": "python_only", "turn1_runtime": {"status": "SKIPPED"}}

    monkeypatch.setattr(llm_service, "_react_predict", fake_react)
    result = llm_service.predict_match(
        "Home", "Away", {"xg_per_match": 1.4}, {"xg_per_match": 1.1}, [],
        match_id=99, prediction_id=f"shadow-failure-{status}", use_llm_turn1=True,
    )
    for key, expected in baseline.items():
        assert result[key] == expected
    assert result["prediction_status"] == "PUBLISHED"
    assert result["prediction_authority"] == "PYTHON"
    assert result["llm_effect"] == "NONE"
    assert result["llm_failure"]["status"] == status


def test_legacy_selector_requires_internal_diagnostic_marker():
    from backend.services.market_service import _python_select_markets
    with pytest.raises(ValueError, match="LEGACY_1X2_DIAGNOSTIC_AUTHORIZATION_REQUIRED"):
        _python_select_markets(
            poisson_data={"p1x2": {"home": 50, "draw": 25, "away": 25}, "p_btts": {"yes": 50},
                          "ou_table": {}, "at_table": {}, "ah_table": {}, "eu_table": {}, "lambda_home": 1.4, "lambda_away": 1.1},
            market_odds=None, h2h=[], turn1_verdict="", home_team="H", away_team="A",
            one_x_two_policy_mode="legacy",
        )


def test_runtime_provider_inventory_has_no_unknown_application_bypass():
    from backend.services import (
        ai_analysis_service, context_brief_service, deepseek_best_bet_service,
        llm_service,
    )
    # The only runtime service modules that retain transport symbols each wrap
    # them in execute_canonical. Provider transport itself and the explicit
    # diagnostic tool are outside application runtime scope.
    allowed = {
        "ai_analysis_service.py", "context_brief_service.py",
        "deepseek_best_bet_service.py", "llm_service.py",
    }
    for path in Path("backend/services").glob("*.py"):
        source = path.read_text()
        if "chat_stream(" in source or "chat_structured_logprobs(" in source:
            assert path.name in allowed, f"UNKNOWN runtime provider path: {path}"
    for module in (ai_analysis_service, context_brief_service, deepseek_best_bet_service, llm_service):
        source = inspect.getsource(module)
        assert "execute_canonical" in source
    assert "purpose=\"ai_analysis\"" in inspect.getsource(ai_analysis_service)


def test_historical_teamstats_without_provenance_is_not_evaluation_eligible():
    from backend.core.llm_evidence import build_evidence_snapshot, feature_contract
    snapshot = build_evidence_snapshot(
        prediction_as_of="2026-01-02T00:00:00Z", historical_strict=True,
        evidence_specs=[{"path": "stats.home.xg", "value": 1.5, "semantic_type": "xg_metric", "source": "team_stats"}],
    )
    item = snapshot["items"][0]
    assert item["availability_status"] == "unknown"
    assert item["provenance_contract"]["fallback_policy"] == "omit_if_provenance_unknown"
    assert feature_contract("result.final_score")["historical_safe"] is False
