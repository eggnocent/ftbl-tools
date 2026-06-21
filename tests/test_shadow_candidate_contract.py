"""Tests for shadow_candidate_contract.py (Phase 24)."""
from __future__ import annotations

import pytest


def _contract():
    from backend.core.prediction.shadow_candidate_contract import SHADOW_V2_PIT_CANDIDATE_V1
    return dict(SHADOW_V2_PIT_CANDIDATE_V1)


# ── 1. Contract valid ─────────────────────────────────────────────────────────

def test_contract_valid():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    result = validate_shadow_candidate_contract(_contract())
    assert result["valid"] is True
    assert result["errors"] == []


# ── 2. candidate_id stable ────────────────────────────────────────────────────

def test_candidate_id_stable():
    c = _contract()
    assert c["candidate_id"] == "shadow_v2_pit_candidate_v1"


# ── 3. bookmaker must be 1xBet ────────────────────────────────────────────────

def test_bookmaker_must_be_1xbet():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad = _contract()
    bad["bookmaker"] = "Bet365"
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("BOOKMAKER_MUST_BE_1XBET" in e for e in result["errors"])


# ── 4. production_allowed true fails ─────────────────────────────────────────

def test_production_allowed_true_fails():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad = _contract()
    bad["production_allowed"] = True
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("PRODUCTION_FLAG_NOT_ALLOWED" in e for e in result["errors"])


# ── 5. uses_llm true fails ───────────────────────────────────────────────────

def test_uses_llm_true_fails():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad = _contract()
    bad["uses_llm"] = True
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("USES_LLM_MUST_BE_FALSE" in e for e in result["errors"])


# ── 6. calibration other than "none" fails for v1 ────────────────────────────

def test_calibration_not_none_fails():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad = _contract()
    bad["calibration"] = "platt"
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("CALIBRATION_MUST_BE_NONE" in e for e in result["errors"])


# ── 7. lambda_source must be canonical PIT adapter ───────────────────────────

def test_lambda_source_must_be_canonical():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad = _contract()
    bad["lambda_source"] = "goals_only"
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("LAMBDA_SOURCE_MUST_BE_CANONICAL" in e for e in result["errors"])


# ── 8. probability_engine must be poisson_independent ────────────────────────

def test_probability_engine_is_poisson_independent():
    c = _contract()
    assert c["probability_engine"] == "poisson_independent"


def test_probability_engine_unknown_fails():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad = _contract()
    bad["probability_engine"] = "lightgbm_classifier"
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("PROBABILITY_ENGINE_NOT_ALLOWED" in e for e in result["errors"])


# ── 9. get_candidate_contract returns copy ────────────────────────────────────

def test_get_candidate_contract_returns_copy():
    from backend.core.prediction.shadow_candidate_contract import get_candidate_contract
    c1 = get_candidate_contract("shadow_v2_pit_candidate_v1")
    c2 = get_candidate_contract("shadow_v2_pit_candidate_v1")
    assert c1 is not c2
    c1["candidate_id"] = "mutated"
    c3 = get_candidate_contract("shadow_v2_pit_candidate_v1")
    assert c3["candidate_id"] == "shadow_v2_pit_candidate_v1"


# ── 10. Unknown candidate_id raises KeyError ──────────────────────────────────

def test_unknown_candidate_id_raises():
    from backend.core.prediction.shadow_candidate_contract import get_candidate_contract
    with pytest.raises(KeyError):
        get_candidate_contract("nonexistent_candidate_xyz")


# ── 11. market_selector must be shadow_v2 ────────────────────────────────────

def test_market_selector_is_shadow_v2():
    c = _contract()
    assert c["market_selector"] == "shadow_v2"


def test_market_selector_wrong_fails():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad = _contract()
    bad["market_selector"] = "production_market_service"
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("MARKET_SELECTOR_NOT_ALLOWED" in e for e in result["errors"])


# ── 12. decision_contract must be llm_free_shadow_v1 ─────────────────────────

def test_decision_contract_is_llm_free():
    c = _contract()
    assert c["decision_contract"] == "llm_free_shadow_v1"


def test_decision_contract_wrong_fails():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad = _contract()
    bad["decision_contract"] = "llm_primary_v1"
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("DECISION_CONTRACT_NOT_ALLOWED" in e for e in result["errors"])


# ── 13. use_pit_lambda must be True ──────────────────────────────────────────

def test_use_pit_lambda_false_fails():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad = _contract()
    bad["use_pit_lambda"] = False
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("USE_PIT_LAMBDA_MUST_BE_TRUE" in e for e in result["errors"])


# ── 14. Missing key fails ────────────────────────────────────────────────────

def test_missing_key_fails():
    from backend.core.prediction.shadow_candidate_contract import validate_shadow_candidate_contract
    bad = _contract()
    del bad["bookmaker"]
    result = validate_shadow_candidate_contract(bad)
    assert result["valid"] is False
    assert any("MISSING_REQUIRED_KEY:bookmaker" in e for e in result["errors"])


# ── 15. NB engine excluded from v1 ───────────────────────────────────────────

def test_nb_engine_excluded_from_v1():
    c = _contract()
    assert c.get("nb_engine_diagnostic_only") is True
    assert c.get("probability_engine") != "negative_binomial_pit_variance"


# ── 16. No production writes in contract module ───────────────────────────────

def test_no_production_writes_in_module():
    import inspect
    import backend.core.prediction.shadow_candidate_contract as mod
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", ".best_bet =", "LightGBM", "XGBoost",
                   "chat_completion(", "calibration.fit"):
        assert banned not in src, f"banned: {banned}"
