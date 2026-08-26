from __future__ import annotations

from backend.services.prediction_readiness_service import build_prediction_readiness


def _audit(*, result="WARN", warnings=None, odds_status="AVAILABLE", ready=True):
    return {
        "graph_audit_result": result,
        "warnings": list(warnings or []),
        "ready_for_prediction_data_layer": ready,
        "details": {
            "odds": {
                "status": odds_status,
                "markets_available": ["1X2", "OVER_UNDER", "BTTS", "AH", "DC"],
            }
        },
    }


def _fresh_1xbet():
    return {
        "h2h": {"implied_home": 0.5, "implied_draw": 0.25, "implied_away": 0.25},
        "totals": {"line": 2.5, "over": 1.92, "under": 2.08, "implied_over": 0.52, "implied_under": 0.48},
        "totals_lines": [
            {"line": 2.5, "over": 1.92, "under": 2.08, "implied_over": 0.52, "implied_under": 0.48},
        ],
        "spreads": {"implied_home": 0.5, "implied_away": 0.5},
        "btts": {"implied_yes": 0.51, "implied_no": 0.49},
        "double_chance": {"1X": 1.2, "12": 1.1, "X2": 1.8},
        "fetched_at": "2026-06-20T10:00:00",
    }


def _model_result():
    return {
        "poisson_probs": {"home": 0.55, "draw": 0.25, "away": 0.20},
        "predictions": {
            "1x2": {"prediction_value": "Home", "home_prob": 0.55},
        },
    }


def test_odds_missing_keeps_probability_but_blocks_market_and_value():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(warnings=["ODDS_1XBET_MISSING"], odds_status="NOT_AVAILABLE"),
        market_odds=None,
        model_result=_model_result(),
        persist_requested=False,
    )

    assert readiness["ready_for_probability_model"] is True
    assert readiness["ready_for_market_selection"] is False
    assert readiness["ready_for_value_bet"] is False
    assert "ODDS_1XBET_MISSING" in readiness["reason_codes"]


def test_persisted_prediction_with_missing_odds_uses_value_bet_label_not_canary_disabled():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(warnings=["ODDS_1XBET_MISSING"], odds_status="NOT_AVAILABLE"),
        market_odds=None,
        model_result=_model_result(),
        persist_requested=True,
    )
    assert "VALUE_BET_DISABLED_MISSING_EXACT_ODDS" in readiness["advisory_reason_codes"]
    assert "PRODUCTION_DISABLED" not in readiness["reason_codes"]
    assert "PRODUCTION_CANARY_DISABLED" not in readiness["reason_codes"]


def test_odds_stale_keeps_probability_but_blocks_market():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(warnings=["ODDS_1XBET_STALE"], odds_status="STALE"),
        market_odds=_fresh_1xbet(),
        model_result=_model_result(),
        persist_requested=False,
    )

    assert readiness["ready_for_probability_model"] is True
    assert readiness["ready_for_market_selection"] is False
    assert "ODDS_1XBET_STALE" in readiness["reason_codes"]


def test_context_audit_fail_is_advisory_when_core_inputs_are_ready():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(result="FAIL", ready=False),
        market_odds=_fresh_1xbet(),
        model_result=_model_result(),
        persist_requested=False,
    )

    assert readiness["ready_for_probability_model"] is True
    assert readiness["ready_for_market_selection"] is True
    assert readiness["blocking_reason_codes"] == []
    assert "AUDIT_FAIL" in readiness["advisory_reason_codes"]


def test_incomplete_cup_context_is_advisory_and_best_bet_stays_active():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=_fresh_1xbet(),
        model_result={
            **_model_result(),
            "best_bet": {"market": "over_under", "selection": "Over 2.5"},
        },
        persist_requested=True,
        match_league="Carabao Cup",
        competition_context={
            "home_parent_competition_key": None,
            "away_parent_competition_key": "Championship",
            "reason_codes": ["CUP_HOME_PARENT_UNRESOLVED", "CUP_TIE_FORMAT_UNKNOWN"],
        },
    )

    assert readiness["ready_for_probability_model"] is True
    assert readiness["ready_for_market_selection"] is True
    assert readiness["selection_status"] == "ACTIVE"
    assert readiness["blocking_reason_codes"] == []
    assert "CUP_HOME_PARENT_UNRESOLVED" in readiness["advisory_reason_codes"]
    assert "CUP_TIE_FORMAT_UNKNOWN" in readiness["advisory_reason_codes"]
    assert "CUP_LEGACY_STATS_FALLBACK" in readiness["advisory_reason_codes"]


def test_unavailable_domestic_cup_context_is_visible_but_non_blocking():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=_fresh_1xbet(),
        model_result={
            **_model_result(),
            "best_bet": {"market": "over_under", "selection": "Over 2.5"},
        },
        persist_requested=True,
        match_league="Carabao Cup",
        competition_context=None,
    )

    assert readiness["ready_for_market_selection"] is True
    assert readiness["selection_status"] == "ACTIVE"
    assert readiness["blocking_reason_codes"] == []
    assert "CUP_CONTEXT_UNAVAILABLE" in readiness["advisory_reason_codes"]
    assert "CUP_LEGACY_STATS_FALLBACK" in readiness["advisory_reason_codes"]


def test_prediction_audit_warning_overrides_raw_optional_strict_failure():
    audit = _audit(result="FAIL", ready=False)
    audit.update({
        "prediction_audit_result": "WARN",
        "blocking_failures": [],
        "advisory_failures": ["STRICT_WHOSCORED_MATCH_ID_MISSING"],
    })
    readiness = build_prediction_readiness(
        audit_snapshot=audit,
        market_odds=_fresh_1xbet(),
        model_result=_model_result(),
        persist_requested=True,
    )

    assert readiness["ready_for_market_selection"] is True
    assert "AUDIT_FAIL" not in readiness["advisory_reason_codes"]


def test_dry_run_sets_persist_false():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=_fresh_1xbet(),
        model_result=_model_result(),
        persist_requested=False,
    )

    assert readiness["ready_for_market_selection"] is True
    assert readiness["ready_for_value_bet"] is True
    assert readiness["ready_for_persist"] is False
    assert "DRY_RUN" in readiness["reason_codes"]


def test_fresh_1xbet_available_sets_market_true():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=_fresh_1xbet(),
        model_result=_model_result(),
        persist_requested=True,
    )

    assert readiness["ready_for_probability_model"] is True
    assert readiness["ready_for_market_selection"] is True
    assert readiness["ready_for_value_bet"] is True
    assert readiness["ready_for_persist"] is True
    assert readiness["reason_codes"] == []


def test_selected_market_missing_blocks_market_selection():
    odds = _fresh_1xbet()
    odds.pop("spreads")
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=odds,
        model_result={
            "poisson_probs": {"home": 0.55, "draw": 0.25, "away": 0.20},
            "asian_handicap": {"side": "Home", "line": "-0.5"},
            "best_bet": {"market": "asian_handicap", "selection": "Home -0.5"},
        },
        persist_requested=False,
    )

    assert readiness["ready_for_probability_model"] is True
    assert readiness["ready_for_market_selection"] is False
    assert "MARKET_AH_MISSING" in readiness["reason_codes"]


def test_missing_non_candidate_market_does_not_block_selected_best_bet():
    odds = _fresh_1xbet()
    odds.pop("spreads")
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=odds,
        model_result={
            "poisson_probs": {"home": 0.55, "draw": 0.25, "away": 0.20},
            "best_bet": {"market": "over_under", "selection": "Over 2.5"},
        },
        persist_requested=False,
    )

    assert readiness["ready_for_market_selection"] is True
    assert readiness["selection_status"] == "ACTIVE"


def test_missing_canonical_identity_is_hard_block():
    audit = _audit(result="FAIL", ready=False)
    audit["hard_failures"] = ["HOME_CANONICAL_TEAM_MISSING"]
    readiness = build_prediction_readiness(
        audit_snapshot=audit,
        market_odds=_fresh_1xbet(),
        model_result={**_model_result(), "best_bet": {"market": "over_under"}},
        persist_requested=True,
    )

    assert readiness["ready_for_probability_model"] is False
    assert readiness["ready_for_market_selection"] is False
    assert readiness["selection_status"] == "SUPPRESSED"
    assert readiness["blocking_reason_codes"] == ["IDENTITY_CANONICAL_MISSING"]


def test_eu_handicap_requires_an_exact_executable_proxy_contract():
    active = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=_fresh_1xbet(),
        model_result={**_model_result(), "best_bet": {"market": "eu_handicap", "selection": "Home +1"}},
        persist_requested=False,
    )
    negative_odds = _fresh_1xbet()
    negative_odds["spreads_lines"] = [{
        "line": -1.5,
        "home": 1.90,
        "away": 2.00,
        "implied_home": 0.51,
        "implied_away": 0.49,
    }]
    negative_active = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=negative_odds,
        model_result={**_model_result(), "best_bet": {"market": "eu_handicap", "selection": "Home -1"}},
        persist_requested=False,
    )
    negative_two_odds = _fresh_1xbet()
    negative_two_odds["spreads_lines"] = [{
        "line": -2.5,
        "home": 3.10,
        "away": 1.42,
        "implied_home": 0.31,
        "implied_away": 0.69,
    }]
    negative_two_active = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=negative_two_odds,
        model_result={**_model_result(), "best_bet": {"market": "eu_handicap", "selection": "Home -2"}},
        persist_requested=False,
    )
    wrong_line_odds = _fresh_1xbet()
    wrong_line_odds["spreads_lines"] = [{
        "line": -1.25,
        "home": 1.90,
        "away": 2.00,
        "implied_home": 0.51,
        "implied_away": 0.49,
    }]
    blocked = build_prediction_readiness(
        audit_snapshot=_audit(),
        market_odds=wrong_line_odds,
        model_result={**_model_result(), "best_bet": {"market": "eu_handicap", "selection": "Home -1"}},
        persist_requested=False,
    )

    assert active["ready_for_market_selection"] is True
    assert negative_active["ready_for_market_selection"] is True
    assert negative_two_active["ready_for_market_selection"] is True
    assert blocked["ready_for_market_selection"] is False
    assert "MARKET_EU_HANDICAP_MISSING" in blocked["blocking_reason_codes"]


def test_player_shadow_warning_does_not_block_probability_model():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(warnings=["PLAYER_FEATURE_SHADOW_ONLY"]),
        market_odds=_fresh_1xbet(),
        model_result=_model_result(),
        persist_requested=False,
    )

    assert readiness["ready_for_probability_model"] is True
    assert readiness["ready_for_market_selection"] is True
    assert "PLAYER_FEATURE_SHADOW_ONLY" in readiness["advisory_reason_codes"]


def test_player_post_kickoff_warning_does_not_block_probability_model():
    readiness = build_prediction_readiness(
        audit_snapshot=_audit(warnings=["PLAYER_POST_KICKOFF_BLOCKED"]),
        market_odds=_fresh_1xbet(),
        model_result=_model_result(),
        persist_requested=False,
    )

    assert readiness["ready_for_probability_model"] is True
    assert readiness["ready_for_market_selection"] is True
    assert "PLAYER_POST_KICKOFF_BLOCKED" in readiness["reason_codes"]
