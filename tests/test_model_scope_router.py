"""Tests for backend/core/prediction/model_scope_router.py (Phase 34)."""
from __future__ import annotations

import inspect
import json
from unittest.mock import MagicMock


def _route(competition, match_id=None):
    from backend.core.prediction.model_scope_router import resolve_model_scope_by_competition
    return resolve_model_scope_by_competition(competition, match_id=match_id)


def _route_match(match):
    from backend.core.prediction.model_scope_router import resolve_model_scope
    return resolve_model_scope(match)


# ── 1. World Cup → national_team ─────────────────────────────────────────────

def test_world_cup_national_team():
    r = _route("FIFA World Cup")
    assert r["model_scope"] == "national_team"
    assert r["model_family"] == "national_team_v1"
    assert r["reason"] == "NT_COMPETITION_MATCHED"


# ── 2. International friendly → national_team ────────────────────────────────

def test_international_friendly_national_team():
    r = _route("FIFA Friendlies")
    assert r["model_scope"] == "national_team"
    assert r["model_family"] == "national_team_v1"


# ── 3. WC Qualifier (various confederations) ─────────────────────────────────

def test_nt_qualifiers():
    for comp in ("UEFA WC Qualifiers", "CONMEBOL WC Qualifiers",
                 "AFC WC Qualifiers", "CAF WC Qualifiers", "CONCACAF WC Qualifiers"):
        r = _route(comp)
        assert r["model_scope"] == "national_team", f"failed for {comp}"


def test_continental_nt_tournaments():
    for comp in ("Copa America", "EURO", "Africa Cup of Nations", "AFC Asian Cup"):
        r = _route(comp)
        assert r["model_scope"] == "national_team", f"failed for {comp}"


# ── 4. Premier League → domestic_league ──────────────────────────────────────

def test_premier_league_domestic_league():
    r = _route("Premier League")
    assert r["model_scope"] == "domestic_league"
    assert r["model_family"] == "domestic_league_legacy"
    assert r["reason"] == "DOMESTIC_LEAGUE_MATCHED"


# ── 5. La Liga → domestic_league ─────────────────────────────────────────────

def test_la_liga_domestic_league():
    r = _route("La Liga")
    assert r["model_scope"] == "domestic_league"
    assert r["model_family"] == "domestic_league_legacy"


def test_major_domestic_leagues():
    for comp in ("Serie A", "Bundesliga", "Ligue 1", "Eredivisie", "Primeira Liga"):
        r = _route(comp)
        assert r["model_scope"] == "domestic_league", f"failed for {comp}"
        assert r["model_family"] == "domestic_league_legacy"


# ── 6. Champions League → continental_club ───────────────────────────────────

def test_champions_league_continental_club():
    r = _route("Champions League")
    assert r["model_scope"] == "continental_club"
    # Phase 34.5: continental_club uses continental_club_legacy for correct provenance
    assert r["model_family"] == "continental_club_legacy"
    assert r["reason"] == "CONTINENTAL_CLUB_COMPETITION_MATCHED"


def test_continental_club_competitions():
    for comp in ("Europa League", "Conference League", "CONMEBOL Libertadores",
                 "CONMEBOL Sudamericana", "Concacaf Champions Cup"):
        r = _route(comp)
        assert r["model_scope"] == "continental_club", f"failed for {comp}"


# ── 7. Domestic cup ───────────────────────────────────────────────────────────

def test_domestic_cup_routing():
    for comp in ("FA Cup", "Carabao Cup", "Copa del Rey", "Coppa Italia",
                 "DFB-Pokal", "Coupe de France"):
        r = _route(comp)
        assert r["model_scope"] == "domestic_cup", f"failed for {comp}"
        assert r["model_family"] == "domestic_league_legacy"


# ── 8. Unknown competition → domestic_league fallback (NOT blocked) ──────────
# Unknown competitions fall to domestic_league_legacy, not UNKNOWN_SCOPE_BLOCKED,
# because NT logic must NOT be applied silently to unknown competitions.

def test_unknown_competition_blocked():
    # Phase 34.5: unknown competition → UNKNOWN_SCOPE_BLOCKED (no silent domestic fallback)
    r = _route("Some Random League")
    assert r["model_scope"] == "UNKNOWN_SCOPE_BLOCKED"
    assert r["model_family"] is None
    assert r["reason"] == "UNKNOWN_SCOPE_BLOCKED"
    assert r["production_allowed"] is False


def test_allow_unknown_flag_is_false_by_default():
    from backend.core.prediction.model_scope_router import ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK
    assert ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK is False


def test_no_competition_blocked():
    r = _route(None)
    assert r["model_scope"] == "UNKNOWN_SCOPE_BLOCKED"
    assert r["model_family"] is None


def test_empty_string_blocked():
    r = _route("")
    assert r["model_scope"] == "UNKNOWN_SCOPE_BLOCKED"


# ── 9. NT V1 not used for domestic_league ────────────────────────────────────

def test_nt_v1_not_used_for_domestic():
    for comp in ("Premier League", "La Liga", "Serie A", "Bundesliga",
                 "Champions League", "FA Cup"):
        r = _route(comp)
        assert r["model_family"] != "national_team_v1", (
            f"NT V1 must not be used for {comp} (scope={r['model_scope']})"
        )
        # Phase 34.5: continental club gets continental_club_legacy, not domestic
        if comp == "Champions League":
            assert r["model_family"] == "continental_club_legacy"


# ── 10. League legacy not used for NT ────────────────────────────────────────

def test_league_legacy_not_used_for_nt():
    for comp in ("FIFA World Cup", "EURO", "Copa America", "FIFA Friendlies",
                 "UEFA WC Qualifiers"):
        r = _route(comp)
        assert r["model_family"] == "national_team_v1", (
            f"NT competitions must use national_team_v1, got {r['model_family']} for {comp}"
        )


# ── 11. FIFA ranking only allowed for NT ─────────────────────────────────────

def test_fifa_ranking_only_nt():
    from backend.core.prediction.model_family_contract import validate_scope_feature_access
    allowed, reason = validate_scope_feature_access("national_team", "fifa_ranking_allowed")
    assert allowed is True
    denied, reason_d = validate_scope_feature_access("domestic_league", "fifa_ranking_allowed")
    assert denied is False
    assert "NT_GUARD" in reason_d


# ── 12. Cross-confed guard only allowed for NT ───────────────────────────────

def test_cross_confed_guard_only_nt():
    from backend.core.prediction.model_family_contract import validate_scope_feature_access
    allowed, _ = validate_scope_feature_access("national_team", "cross_confed_bias_guard")
    assert allowed is True
    denied, reason = validate_scope_feature_access("domestic_league", "cross_confed_bias_guard")
    assert denied is False
    assert "NT_GUARD_NOT_ALLOWED_FOR_LEAGUE" in reason


# ── 13. League season aggregate blocked for NT ───────────────────────────────

def test_league_agg_blocked_for_nt():
    from backend.core.prediction.model_family_contract import validate_scope_feature_access
    denied, reason = validate_scope_feature_access("national_team", "home_away_season_aggregate")
    assert denied is False
    assert "LEAGUE_SEASON_AGG_NOT_ALLOWED_FOR_NT_UNLESS_PIT_SAFE" in reason
    allowed, _ = validate_scope_feature_access("domestic_league", "home_away_season_aggregate")
    assert allowed is True


# ── 14. NT guard assertion helper raises for league ──────────────────────────

def test_assert_scope_is_nt_raises_for_league():
    from backend.core.prediction.model_scope_router import assert_scope_is_nt
    import pytest
    league_result = _route("Premier League")
    with pytest.raises(ValueError, match="NT_GUARD_NOT_ALLOWED_FOR_LEAGUE"):
        assert_scope_is_nt(league_result, "test_tool")


def test_assert_scope_is_nt_ok_for_nt():
    from backend.core.prediction.model_scope_router import assert_scope_is_nt
    nt_result = _route("FIFA World Cup")
    assert_scope_is_nt(nt_result, "test_tool")  # should not raise


# ── 15. League guard assertion raises for NT ─────────────────────────────────

def test_assert_scope_is_league_raises_for_nt():
    from backend.core.prediction.model_scope_router import assert_scope_is_league
    import pytest
    nt_result = _route("FIFA World Cup")
    with pytest.raises(ValueError, match="LEAGUE_SEASON_AGG_NOT_ALLOWED_FOR_NT_UNLESS_PIT_SAFE"):
        assert_scope_is_league(nt_result, "test_tool")


# ── 16. Match object routing (attribute-based) ───────────────────────────────

def test_route_match_object():
    m = MagicMock()
    m.league = "FIFA World Cup"
    m.id = 999
    r = _route_match(m)
    assert r["model_scope"] == "national_team"
    assert r["match_id"] == 999


def test_route_match_dict():
    r = _route_match({"league": "Premier League", "id": 42})
    assert r["model_scope"] == "domestic_league"
    assert r["match_id"] == 42


# ── 17. Output JSON serializable ─────────────────────────────────────────────

def test_output_json_serializable():
    for comp in ("FIFA World Cup", "Premier League", "Champions League", "FA Cup", None):
        r = _route(comp)
        json.loads(json.dumps(r, default=str))


# ── 18. No Prediction writes ─────────────────────────────────────────────────

def test_no_prediction_writes():
    import backend.core.prediction.model_scope_router as mod
    src = inspect.getsource(mod)
    for banned in ("db.add(", "db.commit(", ".best_bet =", "Prediction("):
        assert banned not in src, f"banned: {banned}"


# ── 19. No Match.best_bet update ─────────────────────────────────────────────

def test_no_match_best_bet():
    import backend.core.prediction.model_family_contract as mod
    src = inspect.getsource(mod)
    for banned in (".best_bet =", "db.add(", "db.commit("):
        assert banned not in src, f"banned: {banned}"


# ── 20. No LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call():
    import backend.core.prediction.model_scope_router as router
    import backend.core.prediction.model_family_contract as contract
    for mod in (router, contract):
        src = inspect.getsource(mod)
        for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama"):
            assert banned not in src, f"banned '{banned}' in {mod.__name__}"


# ── 21. No calibration fitting ───────────────────────────────────────────────

def test_no_calibration_fitting():
    import backend.core.prediction.model_scope_router as router
    import backend.core.prediction.model_family_contract as contract
    for mod in (router, contract):
        src = inspect.getsource(mod)
        for banned in ("fit_platt", "LogisticRegression", "calibration.fit"):
            assert banned not in src, f"banned '{banned}' in {mod.__name__}"


# ── 22. No auto bet ──────────────────────────────────────────────────────────

def test_no_auto_bet():
    import backend.tools.audit_model_scope_routing as audit
    src = inspect.getsource(audit)
    for banned in ("place_bet(", "auto_bet", "bet_execute"):
        assert banned not in src, f"banned: {banned}"


# ── 23. production_allowed=False for NT V1 ───────────────────────────────────

def test_nt_production_not_allowed():
    r = _route("FIFA World Cup")
    assert r["production_allowed"] is False


# ── 24. nt_guards_applicable flags ───────────────────────────────────────────

def test_nt_guards_applicable_for_nt():
    r = _route("Copa America")
    assert r["nt_guards_applicable"] is True
    assert r["league_guards_applicable"] is False


def test_league_guards_applicable_for_league():
    r = _route("Bundesliga")
    assert r["league_guards_applicable"] is True
    assert r["nt_guards_applicable"] is False
