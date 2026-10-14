from datetime import datetime, timedelta
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.domestic_cup_policy import (
    DOMESTIC_CUP_POLICY_CHECKSUM,
    DOMESTIC_CUP_POLICY_VERSION,
    evaluate_domestic_cup_policy,
)


NOW = datetime(2026, 8, 26, 12, 0)


def _input_scope() -> dict:
    return {
        "domestic_cup": True,
        "mode": "active",
        "evidence_mode": "FORWARD_PIT",
        "match_competition": "Copa do Brasil",
        "season_key": "2026",
        "home": {
            "scope_source": "PARENT_LEAGUE",
            "competition_key": "Brazil Serie A",
            "pyramid_level": 1,
        },
        "away": {
            "scope_source": "PARENT_LEAGUE",
            "competition_key": "Brazil Serie B",
            "pyramid_level": 2,
        },
    }


def _match_state() -> dict:
    return {
        "competition_key": "Copa do Brasil",
        "season_key": "2026",
        "tie_state": "TWO_LEG_SECOND_AWAY_LEADS",
        "venue_mode": "HOME",
        "resolution_status": "READY",
        "evidence_mode": "FORWARD_PIT",
        "format_resolution_status": "READY",
        "parent_resolution_status": "READY",
        "format_evidence_mode": "FORWARD_PIT",
        "format_family": "MIXED_KNOCKOUT_SINGLE_FINAL",
    }


def _strength_artifact() -> dict:
    return {
        "policy_version": "domestic_cup_strength_shadow_v1",
        "coefficient_version": "strength-test-v1",
        "status": "RESEARCH_ONLY",
        "beta_per_level": 0.2,
    }


def _state_artifact() -> dict:
    return {
        "policy_version": "domestic_cup_match_state_shadow_v1",
        "coefficient_version": "state-test-v1",
        "status": "RESEARCH_ONLY",
        "state_log_effects": {
            "TWO_LEG_SECOND_AWAY_LEADS": {"home": 0.05, "away": -0.05},
        },
        "neutral_log_effects": {
            "HOME": {"home": 0.0, "away": 0.0},
        },
    }


def _market_model_context(**overrides) -> dict:
    return {
        "var_home": None,
        "var_away": None,
        "n_matches": 2,
        "is_cup": True,
        "is_nt": False,
        "match_league": "Copa do Brasil",
        **overrides,
    }


def test_shadow_authority_preserves_legacy_published_lambda_exactly():
    decision = evaluate_domestic_cup_policy(
        match_id=49185,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=_input_scope(),
        match_state=_match_state(),
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority={
            "strength": {"state": "SHADOW"},
            "match_state": {"state": "SHADOW"},
            "joint": {"state": "SHADOW"},
        },
        market_model_context=_market_model_context(),
    )

    assert decision.effective_arm == "CONTROL"
    assert decision.published_lambda == {"home": 1.2, "away": 0.8}
    assert decision.production_effect == "NONE"
    assert decision.used_for_final_prediction is False
    assert decision.candidate_lambdas["strength"] == {"home": 1.466, "away": 0.655}
    assert decision.candidate_lambdas["match_state"] == {"home": 1.577, "away": 0.951}


def test_candidate_probabilities_use_the_production_dixon_coles_engine():
    decision = evaluate_domestic_cup_policy(
        match_id=49185,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=_input_scope(),
        match_state=_match_state(),
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority={
            "strength": {"state": "SHADOW"},
            "match_state": {"state": "SHADOW"},
            "joint": {"state": "SHADOW"},
        },
        market_model_context=_market_model_context(),
    )

    control = decision.candidate_probabilities["control"]
    strength = decision.candidate_probabilities["strength"]
    assert control["p1x2"] == {"home": 46.5, "draw": 27.7, "away": 25.8}
    assert control["btts"] == {"yes": 37.3, "no": 62.7}
    # 33.3 → 32.3: ekspektasi lama di-pin 2026-08-26 (`d5472ca`); jalur O/U
    # sengaja disatukan ke tabel replay setelahnya (`6fcf307`, 2026-09-05
    # "fix(ou): unify probability and time evidence with replay evaluation").
    # Test ini menguji PARITAS dengan engine produksi, jadi nilainya ikut nilai
    # produksi sekarang. `over_2_5` yang bergeser adalah satu-satunya sel yang
    # terpengaruh (p1x2 & btts tak berubah, `dc_rho_effective` tetap 0.0886).
    assert control["over_2_5"] == 32.3
    assert control["market_model"]["model_used"] == "Poisson+DixonColes"
    assert control["market_model"]["dc_rho_effective"] == 0.0886
    assert strength["p1x2"] == {"home": 57.9, "draw": 24.5, "away": 17.6}


def test_authorized_strength_canary_publishes_only_stable_assigned_cohort():
    authority = {
        "strength": {
            "state": "CANARY",
            "canary_percent": 5.0,
            "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
            "artifact_versions": {"strength": "strength-test-v1"},
        },
        "match_state": {"state": "SHADOW"},
        "joint": {"state": "SHADOW"},
    }

    assigned = evaluate_domestic_cup_policy(
        match_id=49015,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=_input_scope(),
        match_state=_match_state(),
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority=authority,
        market_model_context=_market_model_context(),
    )
    control = evaluate_domestic_cup_policy(
        match_id=49185,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=_input_scope(),
        match_state=_match_state(),
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority=authority,
        market_model_context=_market_model_context(),
    )

    assert assigned.effective_arm == "STRENGTH"
    assert assigned.published_lambda == {"home": 1.466, "away": 0.655}
    assert assigned.assignment["strength"] is True
    assert assigned.used_for_final_prediction is True
    assert assigned.production_effect == "LAMBDA_AND_MARKETS"
    assert control.effective_arm == "CONTROL"
    assert control.published_lambda == {"home": 1.2, "away": 0.8}


def test_full_authority_fails_closed_without_exact_production_market_context():
    decision = evaluate_domestic_cup_policy(
        match_id=49185,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=_input_scope(),
        match_state=_match_state(),
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority={
            "strength": {
                "state": "FULL",
                "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
                "artifact_versions": {"strength": "strength-test-v1"},
            },
            "match_state": {"state": "SHADOW"},
            "joint": {"state": "SHADOW"},
        },
    )

    assert decision.effective_arm == "CONTROL"
    assert decision.status == "SHADOW_BLOCKED"
    assert decision.assignment["strength"] is False
    assert decision.candidate_lambdas["strength"] is not None
    assert decision.candidate_probabilities["strength"] is None
    assert "DOMESTIC_CUP_MARKET_MODEL_CONTEXT_REQUIRED" in decision.reason_codes


def test_joint_candidate_applies_strength_before_replacing_legacy_match_state():
    decision = evaluate_domestic_cup_policy(
        match_id=49000,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=_input_scope(),
        match_state=_match_state(),
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority={
            "strength": {"state": "SHADOW"},
            "match_state": {"state": "SHADOW"},
            "joint": {
                "state": "CANARY",
                "canary_percent": 5.0,
                "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
                "artifact_versions": {
                    "strength": "strength-test-v1",
                    "match_state": "state-test-v1",
                },
            },
        },
        market_model_context=_market_model_context(),
    )

    assert decision.candidate_lambdas["joint"] == {"home": 1.926, "away": 0.779}
    assert decision.effective_arm == "JOINT"
    assert decision.published_lambda == {"home": 1.926, "away": 0.779}
    assert decision.applied_components == ("strength", "match_state")


def test_full_authority_fails_closed_for_reconstructed_state_evidence():
    state = _match_state()
    state["evidence_mode"] = "RECONSTRUCTED"
    decision = evaluate_domestic_cup_policy(
        match_id=49185,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=_input_scope(),
        match_state=state,
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority={
            "strength": {"state": "SHADOW"},
            "match_state": {
                "state": "FULL",
                "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
                "artifact_versions": {"match_state": "state-test-v1"},
            },
            "joint": {"state": "SHADOW"},
        },
        market_model_context=_market_model_context(),
    )

    assert decision.effective_arm == "CONTROL"
    assert decision.published_lambda == {"home": 1.2, "away": 0.8}
    assert "DOMESTIC_CUP_MATCH_STATE_FORWARD_EVIDENCE_REQUIRED" in decision.reason_codes


def test_full_strength_authority_fails_closed_for_reconstructed_format_rule():
    state = _match_state()
    state["format_evidence_mode"] = "RECONSTRUCTED"
    decision = evaluate_domestic_cup_policy(
        match_id=49185,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=_input_scope(),
        match_state=state,
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority={
            "strength": {
                "state": "FULL",
                "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
                "artifact_versions": {"strength": "strength-test-v1"},
            },
            "match_state": {"state": "SHADOW"},
            "joint": {"state": "SHADOW"},
        },
        market_model_context=_market_model_context(),
    )

    assert decision.effective_arm == "CONTROL"
    assert decision.used_for_final_prediction is False
    assert "DOMESTIC_CUP_FORMAT_FORWARD_EVIDENCE_REQUIRED" in decision.reason_codes


def test_full_strength_authority_fails_closed_when_scope_evidence_mode_is_missing():
    scope = _input_scope()
    scope.pop("evidence_mode")
    decision = evaluate_domestic_cup_policy(
        match_id=49185,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=scope,
        match_state=_match_state(),
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority={
            "strength": {
                "state": "FULL",
                "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
                "artifact_versions": {"strength": "strength-test-v1"},
            },
            "match_state": {"state": "SHADOW"},
            "joint": {"state": "SHADOW"},
        },
        market_model_context=_market_model_context(),
    )

    assert decision.effective_arm == "CONTROL"
    assert decision.used_for_final_prediction is False
    assert "DOMESTIC_CUP_STRENGTH_FORWARD_EVIDENCE_REQUIRED" in decision.reason_codes


def test_reconstructed_post_kickoff_candidate_is_diagnostic_and_shadow_blocked():
    scope = _input_scope()
    scope["evidence_mode"] = "RECONSTRUCTED"
    state = _match_state()
    state["evidence_mode"] = "RECONSTRUCTED"
    decision = evaluate_domestic_cup_policy(
        match_id=49183,
        kickoff_at=NOW,
        captured_at=NOW,
        input_scope=scope,
        match_state=state,
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority={
            "strength": {"state": "SHADOW"},
            "match_state": {"state": "SHADOW"},
            "joint": {"state": "SHADOW"},
        },
        market_model_context=_market_model_context(),
    )

    assert decision.candidate_lambdas["strength"] is not None
    assert decision.status == "SHADOW_BLOCKED"
    assert decision.effective_arm == "CONTROL"
    assert decision.assignment == {
        "strength": False,
        "match_state": False,
        "joint": False,
    }
    assert "DOMESTIC_CUP_POLICY_RECONSTRUCTED_DIAGNOSTIC" in decision.reason_codes


def test_inconsistent_individual_full_authorities_fail_closed_without_joint_gate():
    decision = evaluate_domestic_cup_policy(
        match_id=49185,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=_input_scope(),
        match_state=_match_state(),
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority={
            "strength": {
                "state": "FULL",
                "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
                "artifact_versions": {"strength": "strength-test-v1"},
            },
            "match_state": {
                "state": "FULL",
                "policy_checksum": DOMESTIC_CUP_POLICY_CHECKSUM,
                "artifact_versions": {"match_state": "state-test-v1"},
            },
            "joint": {"state": "SHADOW"},
        },
        market_model_context=_market_model_context(),
    )

    assert decision.effective_arm == "CONTROL"
    assert "DOMESTIC_CUP_JOINT_AUTHORITY_REQUIRED" in decision.reason_codes


def test_predict_match_shadow_integration_has_golden_production_parity():
    from backend.services.llm_service import predict_match

    home = {"league": "Brazil Serie A", "xg_home_pm": 1.4, "xg_per_match": 1.4}
    away = {"league": "Brazil Serie B", "xg_away_pm": 1.1, "xg_per_match": 1.1}
    kwargs = {
        "use_llm_turn1": False,
        "match_league": "Copa do Brasil",
        "cup_context": {"competition_type": "domestic", "single_match": True},
        "prediction_as_of": NOW.isoformat(),
        "kickoff_at": NOW + timedelta(days=1),
    }

    with patch(
        "backend.services.llm_service._react_predict",
        side_effect=lambda **_kwargs: (
            {"1x2": {"prediction": "Home"}},
            {"turn1": "", "turn2": ""},
        ),
    ):
        baseline = predict_match(
            "Home", "Away", home, away, [],
            prediction_id="phase4-parity-control",
            **kwargs,
        )
        treatment = predict_match(
            "Home", "Away", home, away, [],
            prediction_id="phase4-parity-shadow",
            domestic_cup_policy_context={
                "input_scope": _input_scope(),
                "match_state": _match_state(),
                "strength_artifact": _strength_artifact(),
                "match_state_artifact": _state_artifact(),
                "rollout_authority": {
                    "strength": {"state": "SHADOW"},
                    "match_state": {"state": "SHADOW"},
                    "joint": {"state": "SHADOW"},
                },
                "captured_at": NOW,
            },
            **kwargs,
        )

    assert treatment["poisson_probs"]["lambda_home"] == baseline["poisson_probs"]["lambda_home"]
    assert treatment["poisson_probs"]["lambda_away"] == baseline["poisson_probs"]["lambda_away"]
    assert treatment["poisson_probs"]["p1x2_exact"] == baseline["poisson_probs"]["p1x2_exact"]
    assert treatment["poisson_probs"]["domestic_cup_policy"]["effective_arm"] == "CONTROL"


def test_predict_match_policy_probabilities_match_the_published_nb_ensemble():
    from backend.services.llm_service import predict_match

    home = {
        "league": "Brazil Serie A",
        "xg_home_pm": 1.4,
        "xg_per_match": 1.4,
        "var_goals_home": 2.4,
        "matches_played": 20,
    }
    away = {
        "league": "Brazil Serie B",
        "xg_away_pm": 1.1,
        "xg_per_match": 1.1,
        "var_goals_away": 1.8,
        "matches_played": 20,
    }
    with patch(
        "backend.services.llm_service._react_predict",
        side_effect=lambda **_kwargs: (
            {"1x2": {"prediction": "Home"}},
            {"turn1": "", "turn2": ""},
        ),
    ):
        prediction = predict_match(
            "Home",
            "Away",
            home,
            away,
            [],
            prediction_id="phase4-market-parity",
            match_id=49185,
            use_llm_turn1=False,
            match_league="Copa do Brasil",
            cup_context={"competition_type": "domestic", "single_match": True},
            prediction_as_of=NOW.isoformat(),
            kickoff_at=NOW + timedelta(days=1),
            domestic_cup_policy_context={
                "input_scope": _input_scope(),
                "match_state": _match_state(),
                "strength_artifact": _strength_artifact(),
                "match_state_artifact": _state_artifact(),
                "rollout_authority": {
                    "strength": {"state": "SHADOW"},
                    "match_state": {"state": "SHADOW"},
                    "joint": {"state": "SHADOW"},
                },
                "captured_at": NOW,
            },
        )

    markets = prediction["poisson_probs"]
    control = markets["domestic_cup_policy"]["candidate_probabilities"]["control"]
    assert control["market_model"]["model_used"] == "NegBinomial+DixonColes"
    assert control["p1x2"] == markets["p1x2"]
    assert control["btts"] == markets["p_btts"]
    assert control["over_2_5"] == markets["ou_table"]["2.5"]
    assert markets["domestic_cup_policy"]["published_probabilities"] == control


def test_historical_predict_match_keeps_candidates_but_marks_all_policy_evidence_reconstructed():
    from backend.services.llm_service import predict_match

    input_scope = _input_scope()
    input_scope["match_competition"] = "Carabao Cup"
    with patch(
        "backend.services.llm_service._react_predict",
        side_effect=lambda **_kwargs: (
            {"1x2": {"prediction": "Home"}},
            {"turn1": "", "turn2": ""},
        ),
    ):
        prediction = predict_match(
            "Barnsley",
            "Crewe Alexandra",
            {"league": "League One", "xg_home_pm": 1.4, "xg_per_match": 1.4},
            {"league": "League Two", "xg_away_pm": 1.1, "xg_per_match": 1.1},
            [],
            prediction_id="phase4-reconstructed-diagnostic",
            match_id=49183,
            use_llm_turn1=False,
            match_league="Carabao Cup",
            cup_context={"competition_type": "domestic", "single_match": True},
            prediction_as_of=NOW.isoformat(),
            kickoff_at=NOW,
            historical_evidence_strict=True,
            domestic_cup_policy_context={
                "input_scope": input_scope,
                "match_state": _match_state(),
                "strength_artifact": _strength_artifact(),
                "match_state_artifact": _state_artifact(),
                "rollout_authority": {
                    "strength": {"state": "SHADOW"},
                    "match_state": {"state": "SHADOW"},
                    "joint": {"state": "SHADOW"},
                },
                "captured_at": NOW,
            },
        )

    decision = prediction["poisson_probs"]["domestic_cup_policy"]
    assert decision["input_scope"]["evidence_mode"] == "RECONSTRUCTED"
    assert decision["match_state"]["evidence_mode"] == "RECONSTRUCTED"
    assert decision["candidate_lambdas"]["strength"] is not None
    assert decision["status"] == "SHADOW_BLOCKED"
    assert decision["effective_arm"] == "CONTROL"
    assert decision["assignment"] == {
        "strength": False,
        "match_state": False,
        "joint": False,
    }


def test_predict_match_policy_exception_emits_complete_auditable_control_decision():
    from backend.services.llm_service import predict_match

    home = {"league": "Brazil Serie A", "xg_home_pm": 1.4, "xg_per_match": 1.4}
    away = {"league": "Brazil Serie B", "xg_away_pm": 1.1, "xg_per_match": 1.1}
    policy_context = {
        "input_scope": _input_scope(),
        "match_state": _match_state(),
        "strength_artifact": _strength_artifact(),
        "match_state_artifact": _state_artifact(),
        "rollout_authority": {
            "strength": {"state": "SHADOW"},
            "match_state": {"state": "SHADOW"},
            "joint": {"state": "SHADOW"},
        },
        "captured_at": NOW,
    }

    with (
        patch(
            "backend.services.llm_service._react_predict",
            side_effect=lambda **_kwargs: (
                {"1x2": {"prediction": "Home"}},
                {"turn1": "", "turn2": ""},
            ),
        ),
        patch(
            "backend.services.llm_service.evaluate_domestic_cup_policy",
            side_effect=RuntimeError("synthetic evaluator failure"),
        ),
    ):
        prediction = predict_match(
            "Home",
            "Away",
            home,
            away,
            [],
            prediction_id="phase4-policy-fallback",
            match_id=49185,
            use_llm_turn1=False,
            match_league="Copa do Brasil",
            cup_context={"competition_type": "domestic", "single_match": True},
            prediction_as_of=NOW.isoformat(),
            kickoff_at=NOW + timedelta(days=1),
            domestic_cup_policy_context=policy_context,
        )

    decision = prediction["poisson_probs"]["domestic_cup_policy"]
    published = decision["published_lambda"]
    assert decision["status"] == "CONTROL_FALLBACK"
    assert decision["policy_version"] == DOMESTIC_CUP_POLICY_VERSION
    assert decision["policy_checksum"] == DOMESTIC_CUP_POLICY_CHECKSUM
    assert decision["match_id"] == 49185
    assert decision["effective_arm"] == "CONTROL"
    assert decision["candidate_lambdas"]["control"] == published
    assert decision["legacy_published_lambda"] == published
    assert decision["configured_authority"] == policy_context["rollout_authority"]
    assert decision["input_scope"] == policy_context["input_scope"]
    assert decision["match_state"] == policy_context["match_state"]
    assert decision["assignment"] == {
        "strength": False,
        "match_state": False,
        "joint": False,
    }
    assert decision["production_effect"] == "NONE"
    assert decision["used_for_final_prediction"] is False
    assert decision["is_pre_kickoff"] is True
    assert decision["captured_at"] == NOW.isoformat()
