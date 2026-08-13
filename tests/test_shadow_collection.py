"""Frozen shadow-evidence collection must remain observational and auditable."""
from __future__ import annotations

from datetime import datetime, timezone


def test_primary_collection_treatment_is_frozen_and_legacy_is_not_primary(monkeypatch):
    from backend.core.shadow_collection import LEGACY_SIGNAL, PRIMARY_SIGNAL, collection_assignment, load_collection_config
    config = load_collection_config()
    primary = config["primary_treatment"]
    assert primary["signal"] == PRIMARY_SIGNAL
    assert primary["signal"] != LEGACY_SIGNAL
    assert primary["evidence_mode"] == "context_only"
    assert primary["odds_mode"] == "blinded"
    assert len(primary["treatment_id"]) == 64
    monkeypatch.setenv("SHADOW_COLLECTION_ENABLED", "true")
    assigned = collection_assignment(match_id=7, prediction_as_of="2026-08-12T00:00:00Z", config=config)
    assert assigned["assigned"] is True and assigned["policy_effect"] == "NONE" and assigned["rollout"] == "shadow"


def test_collection_window_and_disabled_default_preserve_baseline(monkeypatch):
    from backend.core.shadow_collection import collection_assignment, load_collection_config
    config = load_collection_config()
    monkeypatch.delenv("SHADOW_COLLECTION_ENABLED", raising=False)
    assert collection_assignment(match_id=1, prediction_as_of="2026-08-12T00:00:00Z", config=config)["reason"] == "COLLECTION_DISABLED"
    monkeypatch.setenv("SHADOW_COLLECTION_ENABLED", "true")
    assert collection_assignment(match_id=1, prediction_as_of="2026-08-10T00:00:00Z", config=config)["reason"] == "OUTSIDE_COLLECTION_WINDOW"


def test_assigned_failure_keeps_denominator_and_frozen_identity(monkeypatch):
    from backend.core.shadow_collection import collection_assignment, load_collection_config
    from backend.services.llm_service import _bind_shadow_collection
    monkeypatch.setenv("SHADOW_COLLECTION_ENABLED", "true")
    assignment = collection_assignment(match_id=9, prediction_as_of="2026-08-12T00:00:00Z", config=load_collection_config())
    result = {"llm_status": "SCHEMA_INVALID", "llm_effect": "NONE", "llm_1x2_policy": {"treatment_identity": {
        "provider": "deepseek", "model": "deepseek-chat", "model_fingerprint": "unknown", "prompt_version": "turn1_v2",
        "schema_version": "turn1_contract_v1", "feature_snapshot_version": "prediction_features_v1", "thinking_mode": True,
    }}}
    _bind_shadow_collection(result, assignment)
    assert result["shadow_collection"]["denominator_status"] == "ASSIGNED"
    assert result["shadow_collection"]["llm_status"] == "SCHEMA_INVALID"
    assert result["llm_1x2_policy"]["treatment_identity"]["treatment_id"] == assignment["treatment"]["treatment_id"]
    assert result["llm_effect"] == "NONE"


def test_collection_health_detects_contamination_and_reports_no_promotion_claim():
    from backend.tools.report_shadow_collection_health import _health, _missingness
    treatment_id = "t" * 64
    rows = [
        {"shadow_collection": {"assigned": True, "llm_status": "AVAILABLE"}, "evaluation_eligible": True, "settled": True,
         "observed_treatment_identity": {"model": "m1"}, "integrity_status": "VALID"},
        {"shadow_collection": {"assigned": True, "llm_status": "SCHEMA_INVALID"}, "evaluation_eligible": False,
         "exclusion_reason": "EVIDENCE_SCHEMA_INVALID", "settled": False, "observed_treatment_identity": {"model": "m2"}, "integrity_status": "VALID"},
    ]
    health = _health(rows, [{"total_estimated_cost": None, "llm_wall_clock_ms": 12}], treatment_id=treatment_id)
    assert health["assigned_predictions"] == 2
    assert health["treatment_contamination"]["status"] == "TREATMENT_CONTAMINATION_DETECTED"
    assert health["promotion_claim"] is False
    missing = _missingness([{**rows[0], "evidence_snapshot": {}, "teamstats_pit_status": "PIT_PROVENANCE_UNKNOWN", "candidate_economics": False}], [])
    assert missing["teamstats_pit_provenance_unknown_rate"] == 1.0


def test_predictive_collection_does_not_require_a_market_quote():
    """Odds-blinded 1X2 signal evaluation must not lose its denominator."""
    from backend.services.prediction_service import PredictionService

    # This is a source-level contract test: exact quote requirements are kept
    # in the Case 2 candidate evaluator, not the 1X2 paired predictor writer.
    import inspect
    source = inspect.getsource(PredictionService._write_llm_counterfactual_snapshot)
    assert 'eligible = bool(match.match_date)' in source
    assert 'MISSING_EXACT_1X2_QUOTE_OR_KICKOFF' not in source


def test_python_baseline_identity_is_frozen_with_counterfactual():
    from backend.services import llm_service
    import inspect
    source = inspect.getsource(llm_service._react_predict)
    assert '"python_baseline_identity"' in source
    assert '"snapshot_hash"' in source


def test_runtime_identity_rejects_mode_and_policy_contamination(monkeypatch):
    from backend.core.shadow_collection import collection_assignment, load_collection_config, runtime_identity_status
    monkeypatch.setenv("SHADOW_COLLECTION_ENABLED", "true")
    assignment = collection_assignment(
        match_id=11, prediction_as_of="2026-08-12T00:00:00Z", config=load_collection_config(),
    )
    observed = dict(assignment["treatment"])
    observed["odds_mode"] = "include"
    assert runtime_identity_status(assignment, observed) == "TREATMENT_RUNTIME_IDENTITY_MISMATCH"
    observed = dict(assignment["treatment"])
    observed["policy_version"] = "another-policy"
    assert runtime_identity_status(assignment, observed) == "TREATMENT_RUNTIME_IDENTITY_MISMATCH"
    observed = dict(assignment["treatment"])
    observed["model_fingerprint"] = "provider-fingerprint"
    assert runtime_identity_status(assignment, observed) == "TREATMENT_RUNTIME_IDENTITY_MISMATCH"


def test_deepseek_endpoint_has_vendor_identity(monkeypatch):
    import backend.core.llm_provider as provider

    monkeypatch.setattr(provider, "_DEEPSEEK_DIALECT", True)
    assert provider.provider_identity() == "deepseek"


def test_production_shadow_profile_cannot_enable_llm_authority():
    from dotenv import dotenv_values

    profile = dotenv_values("config/production_shadow.env")
    assert profile["DEPLOYMENT_SCOPE"] == "RESEARCH_INTERNAL"
    assert profile["SHADOW_COLLECTION_ENABLED"] == "true"
    assert profile["LLM_1X2_BOUNDED_MODE"] == "shadow"
    assert profile["LLM_1X2_BOUNDED_CANARY_PERCENT"] == "0"
    assert profile["LLM_REQUIRED_FOR_PREDICTION"] == "false"
    assert profile["EXECUTION_CAPABILITY_STATUS"] == "DISABLED"


def test_shadow_collection_smoke_traces_assignment_to_settled_case5_and_case6(monkeypatch):
    """A pre-event assigned row remains traceable after deterministic settlement."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from backend.core.shadow_collection import collection_assignment, load_collection_config
    from backend.models import database as dbmod
    from backend.models.database import (
        LLMMarketCandidateSnapshot, LLMPolicyCounterfactualSnapshot,
        LLMPredictionObservabilityAudit, Match,
    )
    from backend.services.deepseek_evaluation_service import register_treatment
    from backend.tools import evaluate_deepseek_treatments as evaluator
    from backend.tools import report_shadow_collection_health as health_report

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    monkeypatch.setenv("SHADOW_COLLECTION_ENABLED", "true")
    assignment = collection_assignment(match_id=4242, prediction_as_of="2026-08-12T10:00:00Z", config=load_collection_config())
    treatment = assignment["treatment"]
    register_treatment(db, treatment)
    match = Match(id=4242, home_team="Home", away_team="Away", league="Fixture League", season="2026",
                  match_date=datetime(2026, 8, 13, 12), status="finished", home_score=2, away_score=1)
    db.add(match)
    observed = dict(treatment)
    collection = {**assignment, "runtime_identity_status": "VALID", "llm_status": "AVAILABLE",
                  "evidence_status": "VALID", "denominator_status": "ASSIGNED",
                  "observed_treatment_identity": observed}
    db.add(LLMPolicyCounterfactualSnapshot(
        match_id=match.id, generated_at=datetime(2026, 8, 12, 10), kickoff_at=match.match_date,
        league=match.league, policy_version=treatment["policy_version"], model=treatment["model"], eligible=True,
        baseline_json={"home": .55, "draw": .25, "away": .20}, deepseek_json={"home": .55, "draw": .25, "away": .20},
        bounded_json={"home": .55, "draw": .25, "away": .20}, treatment_identity_json=treatment,
        integrity_json={"status": "VALID", "snapshot_point_in_time_valid": True, "lookahead_violation": False,
                        "evaluation_eligible": True, "shadow_collection": collection},
        evidence_context_json={"assessment": {"validation_status": "VALID", "raw": {"assessment": "agree"},
                                                  "evidence_snapshot": {"items": [{"path": "context.fixture", "observed_at": "2026-08-12T09:00:00Z", "availability_status": "available"}]}}},
    ))
    db.add(LLMMarketCandidateSnapshot(
        match_id=match.id, candidate_id="candidate-4242", market="asian_handicap", created_at=datetime(2026, 8, 12, 10),
        candidate_json={"candidate_id": "candidate-4242", "market": "asian_handicap", "selection": "Home -0.5", "line": -.5,
                        "odds": 2.0, "settlement_class": "binary", "python_expected_return": .03, "python_price_edge": .02},
        assessment_json={"assessment": "support"}, validation_status="VALID", treatment_identity_json=treatment,
    ))
    db.add(LLMPredictionObservabilityAudit(
        prediction_id="prediction-4242", match_id=match.id, treatment_id=treatment["treatment_id"], created_at=datetime(2026, 8, 12, 10),
        total_logical_calls=1, total_provider_attempts=1, total_estimated_cost=.001, llm_wall_clock_ms=12,
    ))
    db.commit()
    monkeypatch.setattr(evaluator, "SessionLocal", Session)
    monkeypatch.setattr(health_report, "SessionLocal", Session)

    evaluated = evaluator.evaluate(treatment["treatment_id"])
    health = health_report.report(treatment["treatment_id"], day=datetime(2026, 8, 12).date())
    assert evaluated["integrity"]["eligible_rows"] == 1
    assert evaluated["predictive"]["n"] == 1
    assert evaluated["case2_exact_candidate_analysis"][0]["economic"]["n_bets"] == 1
    assert health["health"]["assigned_predictions"] == 1
    assert health["health"]["settled_count"] == 1
    assert health["health"]["p95_latency_ms"] == 12
    db.close()
