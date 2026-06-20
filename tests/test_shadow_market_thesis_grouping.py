"""
Tests for shadow_market_thesis.py (Phase 10.5).

Correlated market clustering / thesis grouping. Pure logic — no DB, no LLM.
"""
from __future__ import annotations

import json
import pytest


def _cand(market, market_type="TOTALS", edge=0.10, score=0.05,
          rclass="ROBUST", quote_bound=True, match_id=15789, raw_odds=1.9):
    return {
        "match_id": match_id, "fixture": "Uzbekistan vs Colombia",
        "market": market, "market_type": market_type,
        "edge": edge, "score": score, "raw_odds": raw_odds,
        "quote_bound": quote_bound, "bookmaker": "1xBet",
        "robustness": {"available": True, "classification": rclass,
                       "pass_rate": 1.0, "min_edge": 0.09},
    }


def _low_totals_three():
    return [
        _cand("UNDER_2_5", edge=0.116, score=0.0666, raw_odds=1.976),
        _cand("UNDER_3_5", edge=0.0681, score=0.0507, raw_odds=1.32),
        _cand("BTTS_NO", market_type="BTTS", edge=0.0929, score=0.0564, raw_odds=1.616),
    ]


# ── 1. Correlated totals grouped into LOW_TOTALS_THESIS ────────────────────────

def test_low_totals_markets_grouped():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    out = group_shadow_candidates_by_thesis(_low_totals_three())
    assert out["thesis_count"] == 1
    g = out["thesis_groups"][0]
    assert g["thesis_id"] == "LOW_TOTALS_THESIS"
    assert g["candidate_count"] == 3
    assert g["match_id"] == 15789


# ── 2. UNDER_2_5 elected primary ───────────────────────────────────────────────

def test_under_2_5_is_primary():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    out = group_shadow_candidates_by_thesis(_low_totals_three())
    g = out["thesis_groups"][0]
    assert g["primary_candidate"]["market"] == "UNDER_2_5"
    assert g["primary_candidate"]["thesis_role"] == "primary"


# ── 3. Secondaries labeled correlated_secondary ───────────────────────────────

def test_secondaries_labeled():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    out = group_shadow_candidates_by_thesis(_low_totals_three())
    g = out["thesis_groups"][0]
    sec_markets = {s["market"] for s in g["secondary_candidates"]}
    assert sec_markets == {"UNDER_3_5", "BTTS_NO"}
    for s in g["secondary_candidates"]:
        assert s["thesis_role"] == "correlated_secondary"
        assert s["primary_market"] == "UNDER_2_5"


# ── 4. exposure_independent=False ──────────────────────────────────────────────

def test_exposure_independent_false():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    cands = _low_totals_three()
    group_shadow_candidates_by_thesis(cands)
    for c in cands:
        assert c["exposure_independent"] is False


# ── 5. exposure warning exists ─────────────────────────────────────────────────

def test_exposure_warning_present():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    cands = _low_totals_three()
    group_shadow_candidates_by_thesis(cands)
    for c in cands:
        assert c["exposure_warning"] == "CORRELATED_MARKETS_DO_NOT_TREAT_AS_INDEPENDENT"
        assert "CORRELATED_MARKETS" in c["exposure_banner"]
        assert "DO_NOT_STACK_AS_INDEPENDENT_BETS" in c["exposure_banner"]


# ── 6. Non-correlated market → separate thesis ────────────────────────────────

def test_non_correlated_separate_thesis():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    cands = _low_totals_three() + [
        _cand("1X2_AWAY", market_type="1X2", edge=0.05, score=0.03),
    ]
    out = group_shadow_candidates_by_thesis(cands)
    thesis_ids = {g["thesis_id"] for g in out["thesis_groups"]}
    assert "LOW_TOTALS_THESIS" in thesis_ids
    assert "AWAY_DOMINANCE_THESIS" in thesis_ids
    assert out["thesis_count"] == 2


# ── 7. Standalone market not marked correlated ────────────────────────────────

def test_standalone_market_not_correlated():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    cands = [_cand("1X2_AWAY", market_type="1X2", edge=0.05, score=0.03)]
    out = group_shadow_candidates_by_thesis(cands)
    g = out["thesis_groups"][0]
    assert g["correlated"] is False
    assert g["primary_candidate"]["thesis_role"] == "standalone"
    assert g["primary_candidate"]["exposure_independent"] is True


# ── 8. Primary election respects robustness > score ───────────────────────────

def test_primary_election_robustness_priority():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    # UNDER_3_5 has higher score but FRAGILE; UNDER_2_5 ROBUST with lower score
    cands = [
        _cand("UNDER_2_5", edge=0.05, score=0.02, rclass="ROBUST"),
        _cand("UNDER_3_5", edge=0.20, score=0.20, rclass="FRAGILE"),
    ]
    out = group_shadow_candidates_by_thesis(cands)
    g = out["thesis_groups"][0]
    # ROBUST beats FRAGILE despite lower score
    assert g["primary_candidate"]["market"] == "UNDER_2_5"


# ── 9. Same robustness → prior/score tiebreak ─────────────────────────────────

def test_tiebreak_by_prior_when_equal_robustness():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    # Both ROBUST, equal score/edge → market prior decides (UNDER_2_5=1.00 > UNDER_3_5=0.80)
    cands = [
        _cand("UNDER_3_5", edge=0.10, score=0.05, rclass="ROBUST"),
        _cand("UNDER_2_5", edge=0.10, score=0.05, rclass="ROBUST"),
    ]
    out = group_shadow_candidates_by_thesis(cands)
    g = out["thesis_groups"][0]
    assert g["primary_candidate"]["market"] == "UNDER_2_5"


# ── 10. Separate matches → separate groups ────────────────────────────────────

def test_separate_matches_separate_groups():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    cands = [
        _cand("UNDER_2_5", match_id=15789),
        _cand("UNDER_2_5", match_id=15790),
    ]
    out = group_shadow_candidates_by_thesis(cands)
    assert out["thesis_count"] == 2
    match_ids = {g["match_id"] for g in out["thesis_groups"]}
    assert match_ids == {15789, 15790}


# ── 11. Output JSON serializable ───────────────────────────────────────────────

def test_output_json_serializable():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    out = group_shadow_candidates_by_thesis(_low_totals_three())
    raw = json.dumps(out, default=str)
    parsed = json.loads(raw)
    assert parsed["thesis_count"] == 1
    assert parsed["candidate_count"] == 3


# ── 12. Guardrails — source inspection ─────────────────────────────────────────

def test_no_db_no_llm_no_market_service():
    import inspect
    import backend.core.prediction.shadow_market_thesis as mod
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", "session.add(",
                   "openai", "ollama", "llm_service", "chat_completion",
                   "_python_select_markets", "market_service", ".best_bet ="):
        assert banned not in src, f"Banned ref: {banned!r}"


# ── 13. Only 1xBet candidates ──────────────────────────────────────────────────

def test_only_1xbet_candidates_preserved():
    from backend.core.prediction.shadow_market_thesis import group_shadow_candidates_by_thesis
    cands = _low_totals_three()
    group_shadow_candidates_by_thesis(cands)
    for c in cands:
        assert c["bookmaker"] == "1xBet"
