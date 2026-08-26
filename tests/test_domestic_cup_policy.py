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
    )

    assert decision.effective_arm == "CONTROL"
    assert decision.published_lambda == {"home": 1.2, "away": 0.8}
    assert decision.production_effect == "NONE"
    assert decision.used_for_final_prediction is False
    assert decision.candidate_lambdas["strength"] == {"home": 1.466, "away": 0.655}
    assert decision.candidate_lambdas["match_state"] == {"home": 1.577, "away": 0.951}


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
        match_id=49017,
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
        input_scope=_input_scope(),
        match_state=_match_state(),
        pre_match_state_lambda={"home": 1.5, "away": 1.0},
        legacy_published_lambda={"home": 1.2, "away": 0.8},
        strength_artifact=_strength_artifact(),
        match_state_artifact=_state_artifact(),
        rollout_authority=authority,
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
    )

    assert assigned.effective_arm == "STRENGTH"
    assert assigned.published_lambda == {"home": 1.466, "away": 0.655}
    assert assigned.assignment["strength"] is True
    assert assigned.used_for_final_prediction is True
    assert assigned.production_effect == "LAMBDA_AND_MARKETS"
    assert control.effective_arm == "CONTROL"
    assert control.published_lambda == {"home": 1.2, "away": 0.8}


def test_joint_candidate_applies_strength_before_replacing_legacy_match_state():
    decision = evaluate_domestic_cup_policy(
        match_id=49008,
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
    )

    assert decision.effective_arm == "CONTROL"
    assert decision.published_lambda == {"home": 1.2, "away": 0.8}
    assert "DOMESTIC_CUP_MATCH_STATE_FORWARD_EVIDENCE_REQUIRED" in decision.reason_codes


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
