"""Production early-canary influence remains bounded and Python-economic."""
from __future__ import annotations

import copy

import pytest


def _identity():
    from backend.core.production_early_canary import load_production_canary_config

    # Unit tests for the original production treatment must not change meaning
    # when another test imports routes.py and loads the live .env V2 config.
    return load_production_canary_config(
        path="config/deepseek_production_early_canary.json",
    )["treatment"]["identity"]


def _v2_identity():
    from backend.core.production_early_canary import load_production_canary_config

    return load_production_canary_config(
        path="config/deepseek_production_canary_evidence_v2.json",
    )["treatment"]["identity"]


def test_non_thinking_evidence_cannot_inherit_old_thinking_treatment_authority():
    from backend.core.llm_bounded_influence import validate_runtime_identity
    expected = _v2_identity()
    observed = {**expected, 'thinking_mode': False}
    assert validate_runtime_identity(expected, observed) == 'TREATMENT_RUNTIME_IDENTITY_MISMATCH'


def _react_inputs():
    """Small public prediction contract for production-path ordering tests."""
    observed_at = "2026-08-12T10:00:00+00:00"
    return {
        "home_team": "Home",
        "away_team": "Away",
        "home_stats": {"xg_per_match": 1.4, "xga_per_match": 1.0},
        "away_stats": {"xg_per_match": 1.1, "xga_per_match": 1.2},
        "h2h": [],
        "home_record": None,
        "away_record": None,
        "home_streaks": None,
        "away_streaks": None,
        "market_odds": None,
        "home_lineup": {"formation": "4-3-3", "observed_at": observed_at},
        "away_lineup": {"formation": "4-4-2", "observed_at": observed_at},
        "poisson_data": {
            "model_used": "Poisson",
            "p1x2": {"home": 55.0, "draw": 27.0, "away": 18.0},
            "p_btts": {"yes": 48.0, "no": 52.0},
            "margin_distribution": {-2: .05, -1: .13, 0: .27, 1: .35, 2: .20},
            "total_distribution": {0: .05, 1: .20, 2: .30, 3: .25, 4: .20},
        },
        "model": "deepseek-v4-flash",
        "league": "Test League",
        "use_llm_turn1": True,
        "match_id": 91827,
        "prediction_as_of": "2026-08-12T11:00:00+00:00",
    }


def _selector_result(kwargs):
    p = kwargs["poisson_data"]["p1x2"]
    pick = max(("Home", "Draw", "Away"), key=lambda name: p[name.lower()])
    return {
        "1x2": {"prediction": pick, "confidence": .55},
        "asian_handicap": {"side": "Home", "line": -.5, "confidence": .52},
        "over_under": {"prediction": "Under", "line": 2.5, "confidence": .54},
        "btts": {"prediction": "No", "confidence": .52},
        "eu_handicap": {"side": "Home", "line": 0, "confidence": .51},
        "double_chance": {"prediction": "1X", "confidence": .60},
        "best_bet": {"market": "1x2", "selection": pick, "confidence": .55},
    }


def test_production_canary_runs_grounded_context_before_adjusted_selector_and_never_legacy(monkeypatch):
    """The only provider work before canary mutation is the grounded P0 signal."""
    from backend.services import llm_service
    import backend.services.market_service as market_service
    import backend.services.best_bet_economics_service as economics_service

    events = []
    context_call = {}

    def select(**kwargs):
        events.append("python_selector")
        return _selector_result(kwargs)

    def context_assessment(**kwargs):
        events.append(f"context:{kwargs['priority']}")
        context_call["production_expected_thinking_mode"] = kwargs[
            "production_expected_thinking_mode"
        ]
        return {
            "validation_status": "VALID",
            "raw": {
                "subject_id": kwargs["candidate"]["subject_id"],
                "evidence_snapshot_id": kwargs["evidence_snapshot"]["evidence_snapshot_id"],
                "assessment": "support", "claims": [], "analysis": "brief",
                "policy_eligible": True,
            },
            "runtime_identity": copy.deepcopy(_identity()),
            "provider_latency_ms": 1200,
        }

    monkeypatch.setattr(llm_service, "_python_select_markets", select)
    monkeypatch.setattr(market_service, "_python_select_markets", select)
    monkeypatch.setattr(llm_service, "_candidate_shadow_assessment", context_assessment)
    monkeypatch.setattr(
        llm_service, "chat_structured_logprobs",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("legacy Turn-1 entered production path")),
    )
    monkeypatch.setattr(
        economics_service, "build_economic_shadow",
        lambda result, _odds: {"best": copy.deepcopy(result.get("best_bet"))},
    )
    assignment = {
        "assigned": True, "assigned_arm": "CANARY", "treatment": _identity(),
        "treatment_id": _identity()["treatment_id"], "max_probability_delta": .01,
        "canary_percent": 5.0,
    }
    result, debug = llm_service._react_predict(
        **_react_inputs(), production_canary_assignment=assignment,
    )

    assert events == ["python_selector", "context:P0", "python_selector"]
    assert context_call["production_expected_thinking_mode"] is True
    assert result["production_canary"]["status"] == "CANARY_APPLIED"
    assert result["1x2"]["home_prob"] == pytest.approx(.56)
    assert result["production_canary"]["applied_delta"] == pytest.approx(.01)
    assert debug["legacy_probe"] == "skipped"
    assert debug["legacy_probe_reason"] == "LEGACY_PROBE_DISABLED_PRODUCTION"


def test_production_control_is_python_only_and_does_not_call_provider(monkeypatch):
    from backend.services import llm_service

    selector_calls = []

    def select(**kwargs):
        selector_calls.append(copy.deepcopy(kwargs["poisson_data"]["p1x2"]))
        return _selector_result(kwargs)

    monkeypatch.setattr(llm_service, "_python_select_markets", select)
    monkeypatch.setattr(
        llm_service, "_candidate_shadow_assessment",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("control called DeepSeek")),
    )
    monkeypatch.setattr(
        llm_service, "chat_structured_logprobs",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("control called legacy Turn-1")),
    )
    assignment = {
        "assigned": False, "assigned_arm": "CONTROL", "treatment": _identity(),
        "treatment_id": _identity()["treatment_id"], "reason": "CONTROL_COHORT",
        "max_probability_delta": .01, "canary_percent": 5.0,
    }
    result, debug = llm_service._react_predict(
        **_react_inputs(), production_canary_assignment=assignment,
    )

    assert len(selector_calls) == 1
    assert result["production_canary"]["status"] == "CONTROL_PYTHON_ONLY"
    assert result["1x2"]["home_prob"] == pytest.approx(.55)
    assert result["llm_effect"] == "NONE"
    assert debug["legacy_probe"] == "skipped"


def test_production_control_builds_v32_mirror_input_without_v2_provider_call(monkeypatch):
    """Mirror eligibility is independent of the 5% arm, but V2 remains uncalled."""
    from backend.services import llm_service

    monkeypatch.setattr(llm_service, "_python_select_markets", lambda **kwargs: _selector_result(kwargs))
    monkeypatch.setattr(
        llm_service, "_candidate_shadow_assessment",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("CONTROL mirror called V2")),
    )
    assignment = {
        "assigned": False, "assigned_arm": "CONTROL", "treatment": _v2_identity(),
        "treatment_id": _v2_identity()["treatment_id"], "reason": "CONTROL_COHORT",
        "max_probability_delta": .01, "canary_percent": 5.0,
        "evidence_min_items": 2, "evidence_min_semantic_categories": 2,
    }

    result, _debug = llm_service._react_predict(
        **_react_inputs(), production_canary_assignment=assignment, v32_shadow_mirror=True,
    )

    mirror = result.pop("_v32_shadow_mirror_input")
    assert result["production_canary"]["status"] == "CONTROL_PYTHON_ONLY"
    assert result["1x2"]["home_prob"] == pytest.approx(.55)
    assert mirror["candidate"]["selection"] == "Home"
    assert mirror["evidence_snapshot"]["mode"] == "grounded_context_v2"
    assert mirror["evidence_snapshot"]["odds_mode"] == "blinded"
    assert mirror["v2_assessment"] is None


def test_unavailable_grounded_signal_reuses_python_baseline_without_recompute(monkeypatch):
    from backend.services import llm_service

    selector_calls = []

    def select(**kwargs):
        selector_calls.append(1)
        return _selector_result(kwargs)

    monkeypatch.setattr(llm_service, "_python_select_markets", select)
    monkeypatch.setattr(llm_service, "_candidate_shadow_assessment", lambda **_kwargs: {
        "validation_status": "EVIDENCE_INSUFFICIENT",
        "raw": {"assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False},
        "runtime_identity": copy.deepcopy(_identity()),
    })
    assignment = {
        "assigned": True, "assigned_arm": "CANARY", "treatment": _identity(),
        "treatment_id": _identity()["treatment_id"], "max_probability_delta": .01,
        "canary_percent": 5.0,
    }
    result, _debug = llm_service._react_predict(
        **_react_inputs(), production_canary_assignment=assignment,
    )

    assert selector_calls == [1]
    assert result["production_canary"]["status"] == "CANARY_UNAVAILABLE"
    assert result["production_canary"]["published_result"]["1x2"] == result["1x2"]


def test_grounded_timeout_falls_back_without_running_adjusted_selector(monkeypatch):
    from backend.services import llm_service

    selector_calls = []
    monkeypatch.setattr(llm_service, "_python_select_markets", lambda **kwargs: (
        selector_calls.append(1) or _selector_result(kwargs)
    ))
    monkeypatch.setattr(llm_service, "_candidate_shadow_assessment", lambda **_kwargs: {
        "validation_status": "LLM_DEADLINE_EXCEEDED",
        "raw": {"assessment": "unavailable", "claims": [], "analysis": "", "policy_eligible": False},
        "provider_runtime": {"status": "LLM_DEADLINE_EXCEEDED"},
    })
    assignment = {
        "assigned": True, "assigned_arm": "CANARY", "treatment": _identity(),
        "treatment_id": _identity()["treatment_id"], "max_probability_delta": .01,
        "canary_percent": 5.0,
    }
    result, _debug = llm_service._react_predict(
        **_react_inputs(), production_canary_assignment=assignment,
    )
    assert selector_calls == [1]
    assert result["production_canary"]["status"] == "CANARY_UNAVAILABLE"
    assert result["prediction_authority"] == "PYTHON"
    assert result["llm_effect"] == "NONE"


def test_neutral_valid_signal_reuses_baseline_market_and_economics(monkeypatch):
    from backend.core.production_early_canary import run_production_canary
    import backend.services.market_service as market_service
    import backend.services.best_bet_economics_service as economics_service

    selector_calls = []
    economics_calls = []
    monkeypatch.setattr(market_service, "_python_select_markets", lambda **kwargs: selector_calls.append(kwargs) or {})
    monkeypatch.setattr(economics_service, "build_economic_shadow", lambda result, _odds: (
        economics_calls.append(result) or {"best": copy.deepcopy(result.get("best_bet"))}
    ))
    control = {"1x2": {"prediction": "Home"}, "best_bet": {"market": "1x2", "selection": "Home"}}
    output = run_production_canary(
        assignment={"assigned": True, "assigned_arm": "CANARY", "treatment": _identity(),
                    "treatment_id": _identity()["treatment_id"], "max_probability_delta": .01},
        observed_identity=_identity(),
        context_assessment={"validation_status": "VALID", "raw": {"assessment": "neutral"}},
        poisson_data={"p1x2": {"home": 55, "draw": 27, "away": 18},
                      "margin_distribution": {-1: .18, 0: .27, 1: .55}},
        selection_kwargs={}, control_result=control, market_odds=None,
    )
    assert selector_calls == []
    assert len(economics_calls) == 1
    assert output["applied_delta"] == 0
    assert output["treatment_market_result"]["1x2"] == control["1x2"]


@pytest.mark.parametrize(
    "composition,expected_cap",
    [
        ({
            "provider_eligible": True, "novel_evidence_count": 0,
            "corroborative_evidence_count": 4, "evidence_categories": ["xg_metric", "xga_metric"],
            "mutation_cap_basis": "CORROBORATIVE_ONLY", "evidence_regime": "corroborative_only",
        }, .005),
        ({
            "provider_eligible": True, "novel_evidence_count": 1,
            "corroborative_evidence_count": 3, "evidence_categories": ["xg_metric", "lineup_status"],
            "mutation_cap_basis": "NOVEL_CONTEXT_PRESENT", "evidence_regime": "novel_context_present",
        }, .01),
    ],
)
def test_evidence_v2_uses_composition_tiered_probability_cap(monkeypatch, composition, expected_cap):
    from backend.core.production_early_canary import run_production_canary
    import backend.services.market_service as market_service
    import backend.services.best_bet_economics_service as economics_service

    monkeypatch.setattr(market_service, "_python_select_markets", lambda **kwargs: _selector_result(kwargs))
    monkeypatch.setattr(economics_service, "build_economic_shadow", lambda result, _odds: {
        "best": copy.deepcopy(result.get("best_bet")), "python_recomputed": True,
    })
    identity = copy.deepcopy(_v2_identity())
    assignment = {
        "assigned": True, "assigned_arm": "CANARY", "treatment": identity,
        "treatment_id": identity["treatment_id"], "max_probability_delta": .01,
        "corroborative_only_max_probability_delta": .005,
    }
    output = run_production_canary(
        assignment=assignment, observed_identity=identity,
        context_assessment={
            "validation_status": "VALID",
            "raw": {"assessment": "support", "evidence_snapshot_id": "e" * 64, "claims": []},
            "evidence_composition": composition,
        },
        poisson_data={"p1x2": {"home": 55, "draw": 27, "away": 18},
                      "margin_distribution": {-1: .18, 0: .27, 1: .55}},
        selection_kwargs={}, control_result={"1x2": {"prediction": "Home"}}, market_odds=None,
    )
    assert output["applied_delta"] == pytest.approx(expected_cap)
    assert output["max_probability_delta"] == pytest.approx(expected_cap)
    assert output["global_max_probability_delta"] == pytest.approx(.01)
    assert output["mutation_cap_basis"] == composition["mutation_cap_basis"]
    assert output["novel_evidence_count"] == composition["novel_evidence_count"]
    assert sum(output["treatment"]["probabilities"].values()) == pytest.approx(1)


def test_evidence_v2_neutral_has_zero_delta_even_with_novel_context(monkeypatch):
    from backend.core.production_early_canary import run_production_canary
    import backend.services.best_bet_economics_service as economics_service

    monkeypatch.setattr(economics_service, "build_economic_shadow", lambda result, _odds: {"best": None})
    identity = copy.deepcopy(_v2_identity())
    output = run_production_canary(
        assignment={
            "assigned": True, "assigned_arm": "CANARY", "treatment": identity,
            "treatment_id": identity["treatment_id"], "max_probability_delta": .01,
            "corroborative_only_max_probability_delta": .005,
        },
        observed_identity=identity,
        context_assessment={
            "validation_status": "VALID", "raw": {"assessment": "neutral"},
            "evidence_composition": {
                "provider_eligible": True, "novel_evidence_count": 1,
                "corroborative_evidence_count": 1, "evidence_categories": ["xg_metric", "lineup_status"],
                "mutation_cap_basis": "NOVEL_CONTEXT_PRESENT", "evidence_regime": "novel_context_present",
            },
        },
        poisson_data={"p1x2": {"home": 55, "draw": 27, "away": 18},
                      "margin_distribution": {-1: .18, 0: .27, 1: .55}},
        selection_kwargs={}, control_result={"1x2": {"prediction": "Home"}}, market_odds=None,
    )
    assert output["applied_delta"] == 0
    assert output["treatment"]["probabilities"] == output["control"]["probabilities"]


def test_evidence_v2_requires_composition_metadata_for_policy_effect(monkeypatch):
    from backend.core.production_early_canary import run_production_canary

    identity = copy.deepcopy(_v2_identity())
    output = run_production_canary(
        assignment={
            "assigned": True, "assigned_arm": "CANARY", "treatment": identity,
            "treatment_id": identity["treatment_id"], "max_probability_delta": .01,
            "corroborative_only_max_probability_delta": .005,
        },
        observed_identity=identity,
        context_assessment={"validation_status": "VALID", "raw": {"assessment": "support"}},
        poisson_data={"p1x2": {"home": 55, "draw": 27, "away": 18},
                      "margin_distribution": {-1: .18, 0: .27, 1: .55}},
        selection_kwargs={}, control_result={"1x2": {"prediction": "Home"}}, market_odds=None,
    )
    assert output["status"] == "CANARY_UNAVAILABLE"
    assert output["reason"] == "EVIDENCE_COMPOSITION_MISSING"


def test_runtime_summary_reports_window_preprocessing_and_critical_latency():
    from backend.core.production_early_canary import production_canary_runtime_summary

    summary = production_canary_runtime_summary(
        assignment={"assigned_arm": "CANARY", "treatment_id": "t1"},
        diagnostic={"status": "CANARY_APPLIED", "applied_delta": .01, "reason": None},
        context_assessment={"validation_status": "VALID"},
        budget_snapshot={
            "created_at": "2026-08-12T12:44:18.250+00:00",
            "absolute_deadline": "2026-08-12T12:45:48.250+00:00",
            "attempts": [{
                # Raw budget purpose; persistence normalizes this to 1x2_context.
                "purpose": "1x2_context_assessment", "priority": "P0",
                "started_at": "2026-08-12T12:44:28.450+00:00",
                "latency_ms": 1200, "status": "SUCCESS",
            }],
        },
        legacy_probe="skipped", legacy_probe_reason="LEGACY_PROBE_DISABLED_PRODUCTION",
    )
    assert summary["total_prediction_window_ms"] == 90_000
    assert summary["preprocessing_duration_ms"] == 10_200
    assert summary["provider_time_available_ms"] == 79_800
    assert summary["actual_provider_latency_ms"] == 1200
    assert summary["mutation_applied"] is True


def test_runtime_summary_reports_the_enforced_stage_deadline_not_the_absolute_one():
    """Angka "waktu tersedia" harus sejalan dengan klasifikasi deadlinenya sendiri.

    Bentuk datanya disalin dari run 2026-09-20 (match 49008): jendela 90 s, reserve
    final-selection 30 s, preprocessing 13,019 s. Dulu `provider_time_available_ms`
    dihitung terhadap `absolute_deadline` sehingga mencetak 76.981 — padahal
    panggilannya dipotong di 46.981 (60 s − 13,019 s) dan dilabeli
    `LLM_STAGE_DEADLINE_EXCEEDED`. Tak ada satu pun angka di baris itu yang bisa
    menjelaskan klasifikasinya; sekarang selisih "tersedia" vs "aktual" = 1 ms.
    """
    from backend.core.production_early_canary import production_canary_runtime_summary

    summary = production_canary_runtime_summary(
        assignment={"assigned_arm": "CANARY", "treatment_id": "t1"},
        diagnostic={"status": "CANARY_UNAVAILABLE", "reason": "EVIDENCE_LLM_STAGE_DEADLINE_EXCEEDED"},
        context_assessment={"validation_status": "LLM_STAGE_DEADLINE_EXCEEDED"},
        budget_snapshot={
            "created_at": "2026-09-20T11:22:00.000+00:00",
            "absolute_deadline": "2026-09-20T11:23:30.000+00:00",   # +90 s
            "final_selection_reserve_s": 30.0,
            "attempts": [{
                "purpose": "1x2_context", "priority": "P0",
                "started_at": "2026-09-20T11:22:13.019+00:00",       # preprocessing 13,019 s
                "deadline_at": "2026-09-20T11:23:00.000+00:00",      # absolute − reserve
                "latency_ms": 46_982, "status": "LLM_STAGE_DEADLINE_EXCEEDED",
            }],
        },
        legacy_probe="skipped", legacy_probe_reason="LEGACY_PROBE_DISABLED_PRODUCTION",
    )

    assert summary["total_prediction_window_ms"] == 90_000
    assert summary["preprocessing_duration_ms"] == 13_019
    assert summary["provider_time_available_ms"] == 46_981     # bukan 76_981
    assert summary["actual_provider_latency_ms"] == 46_982      # lewat 1 ms → itu sebabnya
    assert summary["provider_status"] == "LLM_STAGE_DEADLINE_EXCEEDED"


def test_runtime_summary_falls_back_for_snapshots_without_a_recorded_deadline():
    """Snapshot lama/tangan tak punya `deadline_at` — harus tetap terisi, bukan None."""
    from backend.core.production_early_canary import production_canary_runtime_summary

    summary = production_canary_runtime_summary(
        assignment={"assigned_arm": "CANARY", "treatment_id": "t1"},
        diagnostic={"status": "CANARY_APPLIED", "applied_delta": .01},
        context_assessment={"validation_status": "VALID"},
        budget_snapshot={
            "created_at": "2026-09-20T11:22:00.000+00:00",
            "absolute_deadline": "2026-09-20T11:23:30.000+00:00",
            "attempts": [{
                "purpose": "1x2_context", "priority": "P0",
                "started_at": "2026-09-20T11:22:13.019+00:00",
                "latency_ms": 1_200, "status": "SUCCESS",
            }],
        },
        legacy_probe="skipped", legacy_probe_reason="LEGACY_PROBE_DISABLED_PRODUCTION",
    )

    assert summary["provider_time_available_ms"] == 76_981


def test_runtime_summary_marks_provider_success_as_attempted_no_mutation():
    from backend.core.production_early_canary import production_canary_runtime_summary

    summary = production_canary_runtime_summary(
        assignment={"assigned_arm": "CANARY", "treatment_id": "t1"},
        diagnostic={
            "status": "CANARY_UNAVAILABLE",
            "reason": "EVIDENCE_INSUFFICIENT",
            "treatment_exposure": "NOT_ATTEMPTED",
        },
        context_assessment={"validation_status": "EVIDENCE_INSUFFICIENT"},
        budget_snapshot={
            "created_at": "2026-08-12T12:44:18.250+00:00",
            "absolute_deadline": "2026-08-12T12:45:48.250+00:00",
            "temporal_status": "ELIGIBLE",
            "attempts": [{
                "purpose": "1x2_context_assessment", "priority": "P0",
                "started_at": "2026-08-12T12:44:28.450+00:00",
                "latency_ms": 1200, "status": "SUCCESS",
            }],
        },
        legacy_probe="skipped", legacy_probe_reason="LEGACY_PROBE_DISABLED_PRODUCTION",
    )

    assert summary["provider_status"] == "SUCCESS"
    assert summary["treatment_exposure"] == "ATTEMPTED_NO_MUTATION"
    assert summary["exposure_reason"] == "EVIDENCE_INSUFFICIENT"


def test_temporally_expired_canary_is_not_a_provider_or_evidence_fallback():
    from backend.core.production_early_canary import run_production_canary

    identity = _v2_identity()
    output = run_production_canary(
        assignment={"assigned": True, "assigned_arm": "CANARY", "treatment": identity,
                    "treatment_id": identity["treatment_id"], "max_probability_delta": .01},
        observed_identity=identity,
        context_assessment={"validation_status": "KICKOFF_DEADLINE_EXPIRED", "temporal_status": "KICKOFF_DEADLINE_EXPIRED"},
        poisson_data={"p1x2": {"home": 55, "draw": 27, "away": 18}},
        selection_kwargs={}, control_result={"1x2": {"prediction": "Home"}}, market_odds=None,
    )

    assert output["status"] == "CANARY_NOT_ELIGIBLE_TEMPORAL"
    assert output["llm_treatment_status"] == "NOT_ELIGIBLE_TEMPORAL"
    assert output["treatment_eligible"] is False
    assert output["treatment_exposure"] == "NOT_ATTEMPTED"
    assert output["exposure_reason"] == "KICKOFF_DEADLINE_EXPIRED"


def test_temporal_summary_clamps_window_to_zero_and_records_lateness():
    from backend.core.production_early_canary import production_canary_runtime_summary

    summary = production_canary_runtime_summary(
        assignment={"assigned_arm": "CONTROL", "treatment_id": "t1"},
        diagnostic={"status": "CONTROL_NOT_ELIGIBLE_TEMPORAL", "reason": "KICKOFF_DEADLINE_EXPIRED"},
        context_assessment={"validation_status": "KICKOFF_DEADLINE_EXPIRED"},
        budget_snapshot={
            "created_at": "2026-08-12T12:44:18.250+00:00",
            "absolute_deadline": "2026-08-12T07:20:00+00:00",
            "temporal_status": "KICKOFF_DEADLINE_EXPIRED",
            "remaining_ms": 0,
            "deadline_lateness_ms": 19_441_825,
            "attempts": [],
        },
        legacy_probe="skipped", legacy_probe_reason="LEGACY_PROBE_DISABLED_PRODUCTION",
    )

    assert summary["total_prediction_window_ms"] == 0
    assert summary["provider_time_available_ms"] == 0
    assert summary["deadline_lateness_ms"] == 19_441_825
    assert summary["temporal_status"] == "KICKOFF_DEADLINE_EXPIRED"


def test_assignment_is_deterministic_and_exactly_versioned():
    from backend.core.production_early_canary import deterministic_production_assignment

    first = deterministic_production_assignment(
        91827, percent=5, assignment_version="v1", salt="s1", treatment_identity=_identity(),
    )
    retry = deterministic_production_assignment(
        91827, percent=5, assignment_version="v1", salt="s1", treatment_identity=_identity(),
    )
    assert first == retry
    assert first["assignment_version"] == "v1"
    assert first["assignment_salt"] == "s1"
    assert first["treatment_id"] == _identity()["treatment_id"]
    assert first["assigned_arm"] in {"CONTROL", "CANARY"}


def test_evidence_v2_config_creates_new_identity_without_mutating_old_treatment():
    from backend.core.production_early_canary import load_production_canary_config

    old = load_production_canary_config(path="config/deepseek_production_early_canary.json")
    new = load_production_canary_config(path="config/deepseek_production_canary_evidence_v2.json")
    assert old["treatment"]["treatment_id"] == "1d3a10fbed6d095323859c513ce141e117a2f9e3a140df451afa794c5ed7ac1c"
    assert new["treatment"]["treatment_id"] != old["treatment"]["treatment_id"]
    assert new["treatment"]["identity"]["evidence_mode"] == "grounded_context_v2"
    assert new["treatment"]["identity"]["odds_mode"] == "blinded"
    extensions = new["treatment"]["identity"]["material_extensions"]
    assert extensions["corroborative_only_max_probability_delta"] == .005
    assert extensions["assignment_version"] == "case5_early_canary_v1"


def test_runtime_drift_candidate_is_a_distinct_frozen_treatment():
    from backend.core.production_early_canary import load_production_canary_config

    current = load_production_canary_config(path="config/deepseek_production_canary_evidence_v2.json")
    candidate = load_production_canary_config(
        path="config/deepseek_production_canary_evidence_v2_deepseek_flash_20260926.json"
    )

    assert candidate["treatment"]["identity"]["treatment_id"] != current["treatment"]["identity"]["treatment_id"]
    assert candidate["treatment"]["identity"]["model"] == "deepseek-flash"
    assert candidate["treatment"]["identity"]["model_fingerprint"] == "aeb56401ca74e127821c4f9126dcb669"


def test_grounded_context_v2_assessment_calls_provider_with_corroborative_evidence(monkeypatch, caplog):
    import json
    from backend.core.llm_evidence import build_evidence_snapshot
    from backend.services import llm_service

    snapshot = build_evidence_snapshot(
        prediction_as_of="2026-08-12T11:00:00+00:00", mode="grounded_context_v2", odds_mode="blinded",
        evidence_specs=[
            {"path": "stats.home.xg", "value": 1.5, "semantic_type": "xg_metric", "source": "team_stats", "observed_at": "2026-08-12T10:00:00+00:00", "already_used_by_python_model": True},
            {"path": "stats.away.xga", "value": 1.4, "semantic_type": "xga_metric", "source": "team_stats", "observed_at": "2026-08-12T10:00:00+00:00", "already_used_by_python_model": True},
            {"path": "odds.ou", "value": {"line": 2.5, "over": 1.9}, "semantic_type": "odds_quote", "source": "1xBet", "observed_at": "2026-08-12T10:00:00+00:00", "already_used_by_python_model": True},
        ],
    )
    captured = {}

    def fake_chat(**kwargs):
        captured["prompt"] = kwargs["messages"][-1]["content"]
        captured['request'] = kwargs
        return json.dumps({
            "subject_id": "subject-1", "evidence_snapshot_id": snapshot["evidence_snapshot_id"],
            "assessment": "support", "target_outcome": "Home",
            "reason_codes": ["TEAM_ATTACKING_STRENGTH"],
            "claims": [{
                "claim_code": "TEAM_ATTACKING_STRENGTH", "direction": "supports",
                "evidence_ids": [snapshot["prompt_evidence_ids"][0]],
            }],
            "analysis": "Grounded corroboration only.",
        }), None

    monkeypatch.setattr(llm_service, "chat_structured_logprobs", fake_chat)
    monkeypatch.setattr(llm_service, "execute_canonical", lambda call, **_kwargs: (call(), {"latency_ms": 2}))
    monkeypatch.setattr(
        llm_service,
        'get_last_request_metadata',
        lambda: {
            'thinking_type': 'enabled' if captured['request']['allow_thinking'] else 'disabled',
            'max_tokens': 1024,
        },
    )
    monkeypatch.setattr(llm_service, "get_last_response_metadata", lambda: {
        "provider": "deepseek", "response_model": "deepseek-v4-flash", "system_fingerprint": "fp-test",
    })
    result = llm_service._candidate_shadow_assessment(
        candidate={"subject_id": "subject-1", "market": "1x2_context", "selection": "Home"},
        evidence_snapshot=snapshot, use_case="1x2_context", model="deepseek-v4-flash", priority="P0",
    )
    assert result["validation_status"] == "VALID"
    assert result["provider_status"] == "SUCCESS"
    assert result["evidence_composition"]["provider_eligible"] is True
    assert result["evidence_composition"]["mutation_cap_basis"] == "CORROBORATIVE_ONLY"
    assert "odds.ou" not in captured["prompt"]
    assert "CORROBORATIVE_MODEL_INPUT" in captured["prompt"]
    assert "already reflected in the Python baseline" in captured["prompt"]
    assert captured['request']['allow_thinking'] is False
    assert captured['request']['physical_max_tokens'] == 1024
    assert captured['request']['options']['num_predict'] == 1024
    assert result['runtime_identity']['thinking_mode'] is False

    caplog.set_level("INFO", logger="backend.services.llm_service")
    thinking_result = llm_service._candidate_shadow_assessment(
        candidate={"subject_id": "subject-1", "market": "1x2_context", "selection": "Home"},
        evidence_snapshot=snapshot, use_case="1x2_context", model="deepseek-v4-flash", priority="P0",
        production_expected_thinking_mode=True,
    )
    assert captured['request']['allow_thinking'] is True
    assert captured['request']['physical_max_tokens'] is None
    assert captured['request']['options']['num_predict'] == 1024
    assert thinking_result['runtime_identity']['thinking_mode'] is True
    assert "[LLM-CanaryOutput]" in caplog.text
    assert '"assessment": "support"' in caplog.text


def test_grounded_context_v2_insufficient_categories_never_calls_provider(monkeypatch):
    from backend.core.llm_evidence import build_evidence_snapshot
    from backend.services import llm_service

    snapshot = build_evidence_snapshot(
        prediction_as_of="2026-08-12T11:00:00+00:00", mode="grounded_context_v2", odds_mode="blinded",
        evidence_specs=[
            {"path": "stats.home.xg", "value": 1.5, "semantic_type": "xg_metric", "source": "team_stats", "observed_at": "2026-08-12T10:00:00+00:00", "already_used_by_python_model": True},
            {"path": "stats.away.xg", "value": 1.2, "semantic_type": "xg_metric", "source": "team_stats", "observed_at": "2026-08-12T10:00:00+00:00", "already_used_by_python_model": True},
        ],
    )
    monkeypatch.setattr(
        llm_service, "execute_canonical",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("provider must not be called")),
    )
    result = llm_service._candidate_shadow_assessment(
        candidate={"subject_id": "subject-2", "market": "1x2_context", "selection": "Home"},
        evidence_snapshot=snapshot, use_case="1x2_context", model="deepseek-v4-flash", priority="P0",
    )
    assert result["validation_status"] == "EVIDENCE_INSUFFICIENT"
    assert result["evidence_composition"]["reason"] == "EVIDENCE_INSUFFICIENT_CATEGORIES"


def test_canary_adjusts_probability_and_recomputes_economics_in_python(monkeypatch):
    from backend.core.production_early_canary import run_production_canary
    import backend.services.market_service as market_service
    import backend.services.best_bet_economics_service as economics_service

    selector_calls = []

    def fake_select(**kwargs):
        selector_calls.append(copy.deepcopy(kwargs))
        home = kwargs["poisson_data"]["p1x2"]["home"] / 100
        return {
            "1x2": {"prediction": "Home", "model_pct": home * 100},
            "asian_handicap": {"side": "Home", "line": -0.5, "entry_odds": 2.0},
            "over_under": {}, "btts": {}, "eu_handicap": {}, "double_chance": {},
        }

    def fake_economics(result, _odds):
        home = result["poisson_probs"]["p1x2"]["home"] / 100
        return {
            "best": {
                "market": "asian_handicap", "selection": "Home -0.5",
                "expected_value": (2 * home) - 1, "price_edge": home - 0.5,
            }
        }

    monkeypatch.setattr(market_service, "_python_select_markets", fake_select)
    monkeypatch.setattr(economics_service, "build_economic_shadow", fake_economics)
    control_poisson = {
        "p1x2": {"home": 55.0, "draw": 27.0, "away": 18.0},
        "margin_distribution": {0: 0.27, 1: 0.35, 2: 0.20, -1: 0.18},
    }
    control = {
        "1x2": {"prediction": "Home"},
        "asian_handicap": {"side": "Home", "line": -0.5, "entry_odds": 2.0},
    }
    frozen_control = copy.deepcopy(control)
    output = run_production_canary(
        assignment={
            "assigned": True, "assigned_arm": "CANARY", "treatment": _identity(),
            "treatment_id": _identity()["treatment_id"], "max_probability_delta": 0.01,
        },
        observed_identity=_identity(),
        context_assessment={
            "validation_status": "VALID",
            "raw": {"assessment": "support", "evidence_snapshot_id": "ev-1", "ev": 999, "stake": 999},
        },
        poisson_data=control_poisson,
        selection_kwargs={"poisson_data": {}, "turn1_verdict": "legacy", "market_odds": {}},
        control_result=control,
        market_odds={},
    )
    assert control == frozen_control
    assert output["status"] == "CANARY_APPLIED"
    assert output["prediction_authority"] == "PYTHON_WITH_BOUNDED_LLM_SIGNAL"
    assert output["llm_effect"] == "BOUNDED_PROBABILITY_ADJUSTMENT"
    adjusted = output["treatment"]["probabilities"]
    assert sum(adjusted.values()) == pytest.approx(1.0)
    assert adjusted["Home"] == pytest.approx(0.56)
    assert max(abs(adjusted[key] - output["control"]["probabilities"][key]) for key in adjusted) \
        == pytest.approx(0.01)
    assert output["control"]["economics"]["best"]["expected_value"] == pytest.approx(0.10)
    assert output["treatment"]["economics"]["best"]["expected_value"] == pytest.approx(0.12)
    assert selector_calls[0]["turn1_verdict"] == ""
    assert "ev" not in output["treatment"]
    assert output["treatment"]["stake"] == 1.0
    assert output["treatment"]["stake_policy"] == "flat_unit_existing_policy_v1"


def test_control_arm_is_bitwise_python_pure():
    from backend.core.production_early_canary import run_production_canary

    control = {"1x2": {"prediction": "Home", "home_prob": 0.55}, "best_bet": {"market": "1x2"}}
    output = run_production_canary(
        assignment={"assigned": False, "assigned_arm": "CONTROL", "treatment": _identity(),
                    "treatment_id": _identity()["treatment_id"], "reason": "CONTROL_COHORT"},
        observed_identity={}, context_assessment={},
        poisson_data={"p1x2": {"home": 55, "draw": 27, "away": 18}}, selection_kwargs={},
        control_result=control, market_odds={},
    )
    assert output["status"] == "CONTROL_PYTHON_ONLY"
    assert output["published_result"] == control
    assert output["published_result"] is not control
    assert output["llm_effect"] == "NONE"
    assert output["control"]["probabilities"] == {"Home": .55, "Draw": .27, "Away": .18}


@pytest.mark.parametrize("reason", [
    "PROVIDER_TIMEOUT", "SCHEMA_INVALID", "EVIDENCE_INVALID", "CIRCUIT_OPEN",
    "BUDGET_EXHAUSTED", "DEADLINE_EXCEEDED", "COMPLIANCE_SCOPE_NOT_APPROVED",
])
def test_canary_failure_always_falls_back_to_python(reason):
    from backend.core.production_early_canary import unavailable_production_canary

    control = {"1x2": {"prediction": "Home", "home_prob": 0.55}}
    output = unavailable_production_canary(
        assignment={"assigned": True, "assigned_arm": "CANARY", "treatment_id": "t1"},
        control_result=control, reason=reason,
    )
    assert output["published_result"] == control
    assert output["prediction_authority"] == "PYTHON"
    assert output["llm_treatment_status"] == "UNAVAILABLE"
    assert output["llm_effect"] == "NONE"


def test_evidence_failure_reason_is_normalized_and_keeps_control_probabilities():
    from backend.core.production_early_canary import run_production_canary

    output = run_production_canary(
        assignment={"assigned": True, "assigned_arm": "CANARY", "treatment": _identity(),
                    "treatment_id": _identity()["treatment_id"], "max_probability_delta": .01},
        observed_identity=_identity(),
        context_assessment={"validation_status": "EVIDENCE_INSUFFICIENT", "raw": {}},
        poisson_data={"p1x2": {"home": 55, "draw": 27, "away": 18}},
        selection_kwargs={}, control_result={"1x2": {"prediction": "Home"}}, market_odds={},
    )
    assert output["reason"] == "EVIDENCE_INSUFFICIENT"
    assert output["control"]["probabilities"] == {"Home": .55, "Draw": .27, "Away": .18}


def test_provider_success_with_insufficient_evidence_is_attempted_without_mutation():
    from backend.core.production_early_canary import run_production_canary

    identity = _v2_identity()
    output = run_production_canary(
        assignment={"assigned": True, "assigned_arm": "CANARY", "treatment": identity,
                    "treatment_id": identity["treatment_id"], "max_probability_delta": .01},
        observed_identity=identity,
        context_assessment={
            "validation_status": "EVIDENCE_INSUFFICIENT",
            "provider_status": "SUCCESS",
            "evidence_composition": {
                "provider_eligible": False,
                "reason": "EVIDENCE_INSUFFICIENT_CATEGORIES",
            },
            "raw": {},
        },
        poisson_data={"p1x2": {"home": 55, "draw": 27, "away": 18}},
        selection_kwargs={}, control_result={"1x2": {"prediction": "Home"}}, market_odds={},
    )

    assert output["provider_status"] == "SUCCESS"
    assert output["treatment_eligible"] is True
    assert output["treatment_exposure"] == "ATTEMPTED_NO_MUTATION"
    assert output["exposure_reason"] == "EVIDENCE_INSUFFICIENT"


def test_public_serializer_hides_canary_diagnostics():
    from backend.core.deepseek_compliance import public_analysis_view

    payload = public_analysis_view({
        "prediction": "Home",
        "production_canary": {"treatment_id": "secret", "model_fingerprint": "secret"},
    })
    assert payload == {"prediction": "Home"}


def test_bounded_policy_rejects_probability_delta_above_one_percent():
    from backend.core.production_early_canary import validate_canary_probability_delta

    assert validate_canary_probability_delta("0.01") == 0.01
    with pytest.raises(ValueError, match="INVALID_LLM_CANARY_MAX_PROBABILITY_DELTA"):
        validate_canary_probability_delta("0.0101")


def test_active_case5_treatment_is_required_for_runtime_assignment(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.services.deepseek_evaluation_service import register_treatment
    from backend.core.production_early_canary import load_production_canary_config, production_canary_assignment

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    row = register_treatment(db, _identity())
    row.state = "CANARY"
    row.approved_treatment_id = row.treatment_id
    row.scientific_evaluation_status = "INSUFFICIENT_EVIDENCE"
    row.promotion_decision = "OPERATOR_EARLY_CANARY_APPROVED"
    row.canary_assignment_json = {
        "percent": 5.0, "assignment_version": "case5_early_canary_v1",
        "assignment_salt": "case5_early_canary_v1",
    }
    db.commit()
    monkeypatch.setenv("LLM_INFLUENCE_MODE", "production_early_canary")
    monkeypatch.setenv("CASE5_EARLY_CANARY_PERCENT", "5")
    monkeypatch.setenv("CASE5_CANARY_ASSIGNMENT_VERSION", "case5_early_canary_v1")
    monkeypatch.setenv("CASE5_CANARY_ASSIGNMENT_SALT", "case5_early_canary_v1")
    compliance = {
        "deployment_scope": "PRIVATE_ANALYTICS", "deepseek_policy_effect_allowed": True,
        "execution_capability_status": "DISABLED", "real_money_execution": False, "statuses": [],
    }
    frozen_config = load_production_canary_config(path="config/deepseek_production_early_canary.json")
    first = production_canary_assignment(
        db, cohort_key=12345, config=frozen_config, compliance_result=compliance,
    )
    retry = production_canary_assignment(
        db, cohort_key=12345, config=frozen_config, compliance_result=compliance,
    )
    assert first == retry
    assert first["case5"]["scientific_evaluation_status"] == "INSUFFICIENT_EVIDENCE"
    assert first["case5"]["promotion_decision"] == "OPERATOR_EARLY_CANARY_APPROVED"
    row.kill_switch_active = True
    db.commit()
    killed = production_canary_assignment(
        db, cohort_key=12345, config=frozen_config, compliance_result=compliance,
    )
    assert killed["assigned"] is False
    assert killed["reason"] == "KILL_SWITCH_ACTIVE"
    db.close()


def test_full_case5_treatment_assigns_every_eligible_cohort(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.services.deepseek_evaluation_service import register_treatment
    from backend.core.production_early_canary import load_production_canary_config, production_canary_assignment

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    row = register_treatment(db, _identity())
    row.state = "FULL"
    row.approved_treatment_id = row.treatment_id
    row.promotion_decision = "OPERATOR_MANUAL_FULL_OVERRIDE"
    db.commit()
    monkeypatch.setenv("LLM_INFLUENCE_MODE", "production_early_canary")
    compliance = {
        "deployment_scope": "PRIVATE_ANALYTICS", "deepseek_policy_effect_allowed": True,
        "execution_capability_status": "DISABLED", "real_money_execution": False, "statuses": [],
    }
    frozen_config = load_production_canary_config(path="config/deepseek_production_early_canary.json")

    assignments = [
        production_canary_assignment(db, cohort_key=key, config=frozen_config, compliance_result=compliance)
        for key in (1, 12345, "any-match")
    ]

    assert all(item["assigned"] is True for item in assignments)
    assert all(item["assigned_arm"] == "CANARY" for item in assignments)
    assert all(item["canary_percent"] == 100.0 for item in assignments)
    assert all(item["rollout_state"] == "FULL" for item in assignments)
    db.close()


def test_activation_preflight_checks_latest_response_for_requested_model():
    """A historical matching response must not hide current provider drift."""
    from datetime import datetime, timedelta
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.models.database import LLMProviderAttemptAudit
    from backend.tools.activate_production_early_canary import _latest_runtime_identity
    from backend.core.llm_bounded_influence import validate_runtime_identity

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    expected = _v2_identity()
    requested = expected["material_extensions"]["requested_model"]
    now = datetime.utcnow()
    db.add_all([
        LLMProviderAttemptAudit(
            attempt_id="old-matching", logical_call_id="old", purpose="1x2_context",
            provider="deepseek", requested_model=requested, actual_model="deepseek-v4-flash",
            model_fingerprint=expected["model_fingerprint"], status="SUCCESS", started_at=now,
        ),
        LLMProviderAttemptAudit(
            attempt_id="new-drifted", logical_call_id="new", purpose="1x2_context",
            provider="deepseek", requested_model=requested, actual_model="deepseek-flash",
            model_fingerprint="aeb56401ca74e127821c4f9126dcb669", status="SUCCESS",
            started_at=now + timedelta(seconds=1),
        ),
    ])
    db.commit()

    observed, attempt = _latest_runtime_identity(db, expected)

    assert attempt["attempt_id"] == "new-drifted"
    assert observed["actual_model"] == "deepseek-flash"
    assert validate_runtime_identity(expected, observed) == "TREATMENT_RUNTIME_IDENTITY_MISMATCH"
    db.close()


def test_activation_preflight_does_not_mark_unregistered_runtime_as_ready(monkeypatch):
    from datetime import datetime
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.models.database import LLMProviderAttemptAudit
    import backend.tools.activate_production_early_canary as activation

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    candidate = _v2_identity() | {
        "treatment_id": "candidate-unregistered",
        "model": "deepseek-flash",
        "model_fingerprint": "aeb56401ca74e127821c4f9126dcb669",
    }
    extensions = dict(candidate["material_extensions"])
    extensions["actual_model"] = "deepseek-flash"
    candidate["material_extensions"] = extensions
    db.add(LLMProviderAttemptAudit(
        attempt_id="matching-unregistered", logical_call_id="candidate", purpose="1x2_context",
        provider="deepseek", requested_model=extensions["requested_model"], actual_model="deepseek-flash",
        model_fingerprint=candidate["model_fingerprint"], status="SUCCESS", started_at=datetime.utcnow(),
    ))
    db.commit()
    monkeypatch.setattr(activation, "load_production_canary_config", lambda: {
        "treatment": {"identity": candidate}, "max_probability_delta": .01,
    })
    monkeypatch.setattr(activation, "startup_validation", lambda: {
        "deployment_scope": "PRIVATE_ANALYTICS", "deepseek_policy_effect_allowed": True,
        "execution_capability_status": "DISABLED", "real_money_execution": False, "statuses": [],
    })

    report = activation.validate(db)

    assert report["status"] == "BLOCKED"
    assert report["hard_blockers"] == ["TREATMENT_UNREGISTERED"]
    db.close()


def test_python_selector_can_change_best_bet_only_after_economic_threshold(monkeypatch):
    from backend.core.production_early_canary import run_production_canary
    import backend.services.market_service as market_service
    import backend.services.best_bet_economics_service as economics_service

    def fake_select(**kwargs):
        home = kwargs["poisson_data"]["p1x2"]["home"] / 100
        return {"1x2": {"prediction": "Home"}, "best_bet": None,
                "asian_handicap": {"side": "Home", "line": -0.5, "entry_odds": 2.0, "model_probability": home}}

    def threshold_selector(result, _odds):
        home = result["poisson_probs"]["p1x2"]["home"] / 100
        best = ({"market": "asian_handicap", "selection": "Home -0.5", "expected_value": 2 * home - 1}
                if home > 0.555 else {"market": "1x2", "selection": "Away", "expected_value": 0.01})
        return {"best": best}

    monkeypatch.setattr(market_service, "_python_select_markets", fake_select)
    monkeypatch.setattr(economics_service, "build_economic_shadow", threshold_selector)
    output = run_production_canary(
        assignment={"assigned": True, "assigned_arm": "CANARY", "treatment": _identity(),
                    "treatment_id": _identity()["treatment_id"], "max_probability_delta": .01},
        observed_identity=_identity(),
        context_assessment={"validation_status": "VALID", "raw": {"assessment": "support"}},
        poisson_data={"p1x2": {"home": 55, "draw": 27, "away": 18},
                      "margin_distribution": {0: .27, 1: .35, 2: .20, -1: .18}},
        selection_kwargs={}, control_result={"1x2": {"prediction": "Home"}}, market_odds={},
    )
    assert output["control"]["best_bet"]["market"] == "1x2"
    assert output["treatment"]["best_bet"]["market"] == "asian_handicap"


def test_canary_snapshot_settlement_and_health_are_separate_from_execution():
    from datetime import datetime
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.models.database import EvaluationTreatment, LLMProductionCanarySnapshot, Match
    from backend.services.deepseek_evaluation_service import register_treatment
    from backend.services.paper_trading_settlement_service import settle_match_snapshots
    from backend.tools.report_production_canary_health import build_health_report

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    treatment = register_treatment(db, _identity())
    treatment.state = "CANARY"
    treatment.scientific_evaluation_status = "INSUFFICIENT_EVIDENCE"
    treatment.promotion_decision = "OPERATOR_EARLY_CANARY_APPROVED"
    match = Match(id=991, home_team="H", away_team="A", league="Test League",
                  status="finished", home_score=1, away_score=0,
                  match_date=datetime(2026, 8, 13, 12))
    best = {"market": "asian_handicap", "selection": "Home -0.5", "line": -0.5,
            "settlement_contract": {"profit_by_outcome": [1, .5, 0, -.5, -1]}}
    db.add(match)
    db.add(LLMProductionCanarySnapshot(
        snapshot_id="c" * 64, prediction_id="canary-991", match_id=991,
        treatment_id=treatment.treatment_id, created_at=datetime(2026, 8, 12, 12),
        kickoff_at=match.match_date, assigned_arm="CANARY", assignment_version="case5_early_canary_v1",
        assignment_salt="case5_early_canary_v1", assignment_hash="d" * 64, assignment_bucket=1,
        status="CANARY_APPLIED", llm_effect="BOUNDED_PROBABILITY_ADJUSTMENT", real_money_execution=False,
        control_json={"probabilities": {"Home": .55, "Draw": .27, "Away": .18}, "best_bet": best, "stake": 1},
        treatment_json={"probabilities": {"Home": .56, "Draw": .264, "Away": .176}, "best_bet": best,
                        "published_best_bet": best, "stake": 1},
        integrity_json={"llm_signal": "support", "applied_delta": .01, "max_probability_delta": .01},
    ))
    db.commit()
    assert settle_match_snapshots(db, match) == 1
    stored = db.query(LLMProductionCanarySnapshot).one()
    assert stored.settlement_json["control"]["realized_return_per_unit"] == 1
    assert stored.settlement_json["treatment"]["realized_return_per_unit"] == 1
    health = build_health_report(db, treatment.treatment_id)
    assert health["canary_assigned"] == 1
    assert health["probability_mutation_count"] == 1
    assert health["best_bet_changed_count"] == 0
    assert health["real_money_execution"] is False
    assert db.query(EvaluationTreatment).one().state == "CANARY"
    db.close()


def test_predict_match_preserves_adjusted_poisson_from_canary_adapter(monkeypatch):
    from backend.services import llm_service

    def fake_react(**kwargs):
        adjusted = copy.deepcopy(kwargs["poisson_data"])
        adjusted["p1x2"] = {"home": 56.0, "draw": 26.4, "away": 17.6}
        result = {
            "1x2": {"prediction": "Home", "home_prob": .56, "draw_prob": .264, "away_prob": .176},
            "asian_handicap": {}, "over_under": {}, "btts": {}, "eu_handicap": {},
            "double_chance": {}, "best_bet": None, "poisson_probs": adjusted,
            "prediction_authority": "PYTHON_WITH_BOUNDED_LLM_SIGNAL",
            "llm_effect": "BOUNDED_PROBABILITY_ADJUSTMENT",
            "production_canary": {"status": "CANARY_APPLIED"},
        }
        return result, {"turn1": "", "turn2": "python_select", "turn1_runtime": {"status": "SUCCESS"}}

    monkeypatch.setattr(llm_service, "_react_predict", fake_react)
    result = llm_service.predict_match(
        "Home", "Away", {"xg_per_match": 1.4}, {"xg_per_match": 1.1}, [],
        match_id=123, prediction_id="canary-wiring-123", use_llm_turn1=True,
        production_canary_assignment={"assigned": True, "assigned_arm": "CANARY"},
    )
    assert result["poisson_probs"]["p1x2"] == {"home": 56.0, "draw": 26.4, "away": 17.6}
    assert result["prediction_authority"] == "PYTHON_WITH_BOUNDED_LLM_SIGNAL"
    assert result["llm_effect"] == "BOUNDED_PROBABILITY_ADJUSTMENT"


def test_prediction_service_persists_canary_fallback_denominator():
    from datetime import datetime
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.models.database import LLMProductionCanarySnapshot, Match
    from backend.services.prediction_service import PredictionService

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    match = Match(id=992, home_team="H", away_team="A", league="L", match_date=datetime(2026, 8, 14))
    db.add(match); db.commit()
    service = object.__new__(PredictionService)
    service.db = db
    service._write_production_canary_snapshot(match, {
        "production_canary": {
            "status": "CANARY_UNAVAILABLE", "reason": "EVIDENCE_INSUFFICIENT",
            "assigned_arm": "CANARY", "treatment_id": _identity()["treatment_id"],
            "llm_effect": "NONE", "prediction_authority": "PYTHON",
            "llm_treatment_status": "UNAVAILABLE", "real_money_execution": False,
            "provider_status": "SUCCESS", "treatment_eligible": True,
            "treatment_exposure": "ATTEMPTED_NO_MUTATION",
            "exposure_reason": "EVIDENCE_INSUFFICIENT",
            "control": {"probabilities": {"Home": .55, "Draw": .27, "Away": .18}},
            "assignment": {
                "treatment_id": _identity()["treatment_id"], "assignment_version": "v1",
                "assignment_salt": "s1", "assignment_hash": "e" * 64, "bucket": 1,
            },
        },
    }, prediction_id="canary-fallback-992")
    row = db.query(LLMProductionCanarySnapshot).one()
    assert row.assigned_arm == "CANARY"
    assert row.status == "CANARY_UNAVAILABLE"
    assert row.fallback_reason == "EVIDENCE_INSUFFICIENT"
    assert row.integrity_json["provider_status"] == "SUCCESS"
    assert row.integrity_json["treatment_exposure"] == "ATTEMPTED_NO_MUTATION"
    assert row.treatment_json is None
    assert row.real_money_execution is False
    db.close()


def test_canary_observation_identity_deduplicates_retry_but_keeps_new_prediction_run():
    from datetime import datetime
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.models.database import LLMProductionCanarySnapshot, Match
    from backend.services.prediction_service import PredictionService

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    match = Match(id=993, home_team="H", away_team="A", league="L", match_date=datetime(2026, 8, 14))
    db.add(match); db.commit()
    service = object.__new__(PredictionService)
    service.db = db
    diagnostic = {
        "production_canary": {
            "status": "CANARY_UNAVAILABLE", "reason": "EVIDENCE_INSUFFICIENT",
            "assigned_arm": "CANARY", "treatment_id": _identity()["treatment_id"],
            "llm_effect": "NONE", "prediction_authority": "PYTHON",
            "llm_treatment_status": "UNAVAILABLE", "real_money_execution": False,
            "control": {"probabilities": {"Home": .55, "Draw": .27, "Away": .18}},
            "assignment": {
                "treatment_id": _identity()["treatment_id"], "assignment_version": "v1",
                "assignment_salt": "s1", "assignment_hash": "e" * 64, "bucket": 1,
            },
        },
    }

    service._write_production_canary_snapshot(match, diagnostic, prediction_id="prediction-A")
    service._write_production_canary_snapshot(match, diagnostic, prediction_id="prediction-A")
    service._write_production_canary_snapshot(match, diagnostic, prediction_id="prediction-B")

    rows = db.query(LLMProductionCanarySnapshot).order_by(LLMProductionCanarySnapshot.id).all()
    assert [row.prediction_id for row in rows] == ["prediction-A", "prediction-B"]
    assert rows[0].assignment_id == rows[1].assignment_id
    assert rows[0].observation_id != rows[1].observation_id
    assert len({row.snapshot_id for row in rows}) == 2
    db.close()


def test_canary_health_counts_unique_assignment_matches_and_prediction_observations():
    from datetime import datetime
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.models.database import EvaluationTreatment, LLMProductionCanarySnapshot, LLMProviderAttemptAudit
    from backend.services.deepseek_evaluation_service import register_treatment
    from backend.tools.report_production_canary_health import build_health_report

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    treatment = register_treatment(db, _identity())
    treatment.state = "CANARY"
    for index, prediction_id in enumerate(("A", "B"), start=1):
        temporal = prediction_id == "B"
        db.add(LLMProductionCanarySnapshot(
            snapshot_id=str(index) * 64, observation_id=str(index + 2) * 64,
            assignment_id="a" * 64, prediction_id=prediction_id, match_id=991,
            treatment_id=treatment.treatment_id, created_at=datetime(2026, 8, 12, 12, index),
            assigned_arm="CANARY", assignment_version="v1", assignment_salt="s1",
            assignment_hash="b" * 64, assignment_bucket=1, status="CANARY_UNAVAILABLE",
            llm_effect="NONE", fallback_reason="KICKOFF_DEADLINE_EXPIRED" if temporal else "EVIDENCE_INSUFFICIENT",
            real_money_execution=False, control_json={}, treatment_json=None,
            integrity_json={"treatment_eligible": not temporal,
                            "treatment_exposure": "NOT_ATTEMPTED" if temporal else "ATTEMPTED_NO_MUTATION",
                            "exposure_reason": "KICKOFF_DEADLINE_EXPIRED" if temporal else "EVIDENCE_INSUFFICIENT"},
        ))
    db.add_all([
        LLMProviderAttemptAudit(
            attempt_id="c" * 64, logical_call_id="critical-A", prediction_id="A",
            treatment_id=treatment.treatment_id, purpose="1x2_context", provider="deepseek",
            started_at=datetime(2026, 8, 12, 12), completed_at=datetime(2026, 8, 12, 12),
            latency_ms=120, status="SUCCESS", retry_index=0,
        ),
        LLMProviderAttemptAudit(
            attempt_id="d" * 64, logical_call_id="legacy-A", prediction_id="A",
            treatment_id="old-treatment", purpose="canonical_turn1", provider="deepseek",
            started_at=datetime(2026, 8, 12, 12), completed_at=datetime(2026, 8, 12, 12),
            latency_ms=80_000, status="SUCCESS", retry_index=0,
        ),
    ])
    db.commit()
    health = build_health_report(db, treatment.treatment_id)
    assert health["unique_assigned_matches"] == 1
    assert health["prediction_observations"] == 2
    assert health["canary_observations"] == 2
    assert health["control_observations"] == 0
    # Backwards-compatible operational counter is now explicitly observation-based.
    assert health["canary_assigned"] == 2
    assert health["assigned_canary_count"] == 2
    assert health["eligible_canary_count"] == 1
    assert health["provider_attempted_count"] == 1
    assert health["attempted_no_mutation_count"] == 1
    assert health["evidence_insufficient_after_provider_count"] == 1
    assert health["treatment_applied_count"] == 0
    assert health["temporal_expired_count"] == 1
    assert health["current_treatment_critical_latency"]["p95_ms"] == 120
    assert health["historical_legacy_latency"]["p95_ms"] == 80_000
    assert health["p95_provider_latency_ms"] == 120
    assert db.query(EvaluationTreatment).one().state == "CANARY"
    db.close()


def test_live_like_missing_lineup_v2_still_builds_grounded_corroborative_signal(monkeypatch):
    """Mirassol/LDU-like coverage: xG/xGA exists, lineup/odds do not."""
    from backend.core.llm_evidence import evidence_sufficiency
    from backend.core.production_early_canary import load_production_canary_config
    from backend.services import llm_service
    import backend.services.market_service as market_service
    import backend.services.best_bet_economics_service as economics_service

    config = load_production_canary_config(path="config/deepseek_production_canary_evidence_v2.json")
    identity = config["treatment"]["identity"]
    seen = {}

    def assessment(**kwargs):
        snapshot = kwargs["evidence_snapshot"]
        composition = evidence_sufficiency(snapshot, use_case="1x2_context")
        seen.update({"snapshot": snapshot, "composition": composition})
        return {
            "validation_status": "VALID",
            "raw": {
                "subject_id": kwargs["candidate"]["subject_id"],
                "evidence_snapshot_id": snapshot["evidence_snapshot_id"],
                "assessment": "support", "target_outcome": "Home",
                "reason_codes": ["TEAM_ATTACKING_STRENGTH"], "claims": [], "analysis": "",
            },
            "runtime_identity": {
                "provider": identity["provider"], "actual_model": identity["model"],
                "model_fingerprint": identity["model_fingerprint"],
            },
            "provider_runtime": {"status": "SUCCESS"},
            "evidence_composition": composition,
        }

    monkeypatch.setattr(llm_service, "_candidate_shadow_assessment", assessment)
    monkeypatch.setattr(llm_service, "_python_select_markets", lambda **kwargs: _selector_result(kwargs))
    monkeypatch.setattr(market_service, "_python_select_markets", lambda **kwargs: _selector_result(kwargs))
    monkeypatch.setattr(economics_service, "build_economic_shadow", lambda result, _odds: {"best": result.get("best_bet")})
    inputs = _react_inputs()
    inputs.update({"home_lineup": None, "away_lineup": None, "market_odds": None})
    assignment = {
        "assigned": True, "assigned_arm": "CANARY", "treatment": identity,
        "treatment_id": identity["treatment_id"], "max_probability_delta": .01,
        "corroborative_only_max_probability_delta": .005,
        "evidence_min_items": 2, "evidence_min_semantic_categories": 2,
        "canary_percent": 5.0,
    }
    result, _debug = llm_service._react_predict(**inputs, production_canary_assignment=assignment)
    assert seen["snapshot"]["mode"] == "grounded_context_v2"
    assert seen["composition"]["provider_eligible"] is True
    assert seen["composition"]["mutation_cap_basis"] == "CORROBORATIVE_ONLY"
    assert result["production_canary"]["applied_delta"] == pytest.approx(.005)
    assert result["production_canary"]["treatment"]["probabilities"]["Home"] == pytest.approx(.555)
    assert result["production_canary"]["treatment"]["economics"] is not None
