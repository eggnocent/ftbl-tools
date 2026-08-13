"""Case 6 cost, latency, quality, and privacy observability contracts."""
from __future__ import annotations

from backend.core.llm_observability import (
    PricingRegistry, aggregate_attempts, normalize_error, operational_report, safe_metadata,
)
from backend.core.prediction_llm_budget import PredictionLLMBudget, PredictionLLMBudgetConfig
from backend.services.llm_observability_service import cost_quality_join


def _registry() -> PricingRegistry:
    return PricingRegistry({"pricing_version": "prices-2026-01", "entries": [{
        "provider": "openai", "model": "deepseek-chat", "effective_from": "2026-01-01",
        "input_cost_per_million": 2.0, "output_cost_per_million": 4.0,
        "cached_input_cost_per_million": .5, "currency": "USD",
    }]})


def test_pricing_usage_cache_and_historical_version_are_explicit():
    priced = _registry().estimate(provider="openai", model="deepseek-chat", input_tokens=1000, output_tokens=500,
                                  reasoning_tokens=None, cached_input_tokens=200, at="2026-02-01")
    assert priced["pricing_version"] == "prices-2026-01"
    assert priced["estimated_cost"] == 0.0037  # 800*2 + 200*.5 + 500*4 per million
    unknown = _registry().estimate(provider="openai", model="other", input_tokens=1, output_tokens=1,
                                   reasoning_tokens=None, cached_input_tokens=None)
    assert unknown["estimated_cost"] is None and unknown["pricing_status"] == "COST_PRICING_UNKNOWN"
    missing = _registry().estimate(provider="openai", model="deepseek-chat", input_tokens=None, output_tokens=1,
                                   reasoning_tokens=None, cached_input_tokens=None)
    assert missing["estimated_cost"] is None and missing["pricing_status"] == "USAGE_UNAVAILABLE"


def test_budget_captures_usage_and_logical_aggregate(monkeypatch):
    from backend.core import prediction_llm_budget as budget_module
    monkeypatch.setattr(budget_module.PricingRegistry, "load", lambda: _registry())
    config = PredictionLLMBudgetConfig(max_total_calls=3, max_logical_calls=3, max_provider_attempts_per_logical=3,
                                       max_window_s=60, kickoff_safety_margin_s=0, estimated_request_s=0, canonical_reserved_slots=0)
    # Keep the constructor explicit so the audit does not depend on a registry.
    from datetime import datetime, timedelta, timezone
    budget = PredictionLLMBudget("pred", 7, datetime.now(timezone.utc), datetime.now(timezone.utc) + timedelta(seconds=60), config)
    budget.admit_logical(purpose="ah_candidate_assessment", priority="P2", logical_id="ah:1")
    budget.reserve_provider_attempt(logical_id="ah:1")
    budget.complete(logical_id="ah:1", success=True, latency_ms=12, provider_metadata={
        "provider": "openai", "requested_model": "deepseek-chat", "response_model": "deepseek-chat", "system_fingerprint": "fp",
        "prompt_tokens": 100, "completion_tokens": 50, "reasoning_tokens": 10, "cache_hit_tokens": 20,
    })
    snap = budget.snapshot(); attempt = snap["attempts"][0]; logical = snap["logical_calls"][0]
    assert attempt["input_tokens"] == 100 and attempt["cached_input_tokens"] == 20 and attempt["cache_hit"] is True
    assert attempt["attempt_id"] and attempt["pricing_version"] == "prices-2026-01"
    assert logical["total_attempts"] == 1 and logical["total_input_tokens"] == 100


def test_late_response_telemetry_persists_without_becoming_success():
    from datetime import datetime
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.models.database import LLMProviderAttemptAudit
    from backend.services.llm_observability_service import persist_budget_observability

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    snapshot = {
        "prediction_id": "late-prediction", "match_id": 99,
        "created_at": "2026-08-12T12:00:00+00:00",
        "absolute_deadline": "2026-08-12T12:01:30+00:00",
        "cumulative_latency_ms": 80138, "deadline_aborted_count": 1,
        "attempts": [{
            "attempt_id": "late-attempt", "logical_id": "late-prediction:context",
            "purpose": "1x2_context", "priority": "P0", "provider_attempt": 1,
            "provider": "deepseek", "transport_protocol": "openai_compatible",
            "requested_model": "deepseek-v4-flash", "provider_model": "deepseek-v4-flash",
            "provider_fingerprint": "fp-live", "started_at": "2026-08-12T12:00:10+00:00",
            "completed_at": "2026-08-12T12:01:30.250+00:00", "latency_ms": 80138,
            "status": "LATE_RESPONSE", "error_class": "DEADLINE_EXCEEDED",
            "input_tokens": 4650, "output_tokens": 8684, "reasoning_tokens": 8400,
            "cached_input_tokens": 384, "cache_hit": True, "http_status": 200,
            "late_response": True, "late_by_ms": 250, "currency": "USD",
            "estimated_cost": None,
        }],
        "logical_calls": [{
            "logical_call_id": "late-prediction:context", "purpose": "1x2_context",
            "priority": "P0", "started_at": "2026-08-12T12:00:10+00:00",
            "completed_at": "2026-08-12T12:01:30.250+00:00", "total_attempts": 1,
            "retry_count": 0, "total_latency_ms": 80138, "end_to_end_latency_ms": 80138,
            "total_input_tokens": 4650, "total_output_tokens": 8684,
            "total_reasoning_tokens": 8400, "total_estimated_cost": None,
            "final_status": "LLM_DEADLINE_EXCEEDED", "budget_outcome": "LLM_DEADLINE_EXCEEDED",
            "metadata": {},
        }],
    }
    persist_budget_observability(db, budget_snapshot=snapshot, treatment_identity={"treatment_id": "t1"})
    db.commit()
    row = db.query(LLMProviderAttemptAudit).one()
    assert row.status == "LATE_RESPONSE"
    assert row.provider == "deepseek"
    assert row.actual_model == "deepseek-v4-flash"
    assert row.model_fingerprint == "fp-live"
    assert row.input_tokens == 4650 and row.output_tokens == 8684
    assert row.http_status == 200
    assert row.metadata_json["late_by_ms"] == 250
    assert row.metadata_json["transport_protocol"] == "openai_compatible"
    db.close()


def test_cost_soft_limit_is_observability_only(monkeypatch):
    from backend.core import prediction_llm_budget as budget_module
    monkeypatch.setattr(budget_module.PricingRegistry, "load", lambda: _registry())
    from datetime import datetime, timedelta, timezone
    config = PredictionLLMBudgetConfig(max_total_calls=1, max_logical_calls=1, max_provider_attempts_per_logical=1,
                                       max_window_s=60, kickoff_safety_margin_s=0, estimated_request_s=0,
                                       canonical_reserved_slots=0, soft_cost_limit_usd=.000001)
    budget = PredictionLLMBudget("soft", 1, datetime.now(timezone.utc), datetime.now(timezone.utc) + timedelta(seconds=60), config)
    budget.admit_logical(purpose="canonical_turn1", priority="P0", logical_id="turn1")
    budget.reserve_provider_attempt(logical_id="turn1")
    budget.complete(logical_id="turn1", success=True, provider_metadata={"provider": "openai", "response_model": "deepseek-chat",
                    "prompt_tokens": 10, "completion_tokens": 10})
    assert budget.snapshot()["cost_soft_limit_exceeded"] is True
    assert budget.status == "ACTIVE"


def test_retry_cost_aggregation_and_consensus_isolation():
    attempts = [
        {"purpose": "canonical_turn1", "status": "SUCCESS", "estimated_cost": .01, "latency_ms": 10, "input_tokens": 10, "output_tokens": 2},
        {"purpose": "consensus_probe", "status": "SUCCESS", "estimated_cost": .03, "latency_ms": 30, "input_tokens": 30, "output_tokens": 3},
        {"purpose": "ah_candidate_assessment", "status": "RETRIED", "estimated_cost": .02, "latency_ms": 20, "input_tokens": 20, "output_tokens": 2},
        {"purpose": "ah_candidate_assessment", "status": "SUCCESS", "estimated_cost": .02, "latency_ms": 20, "input_tokens": 20, "output_tokens": 2},
    ]
    report = operational_report(attempts, [], [])
    assert report["by_purpose"]["consensus_probe"]["total_estimated_cost"] == .03
    assert report["by_purpose"]["ah_candidate_assessment"]["total_estimated_cost"] == .04
    assert report["by_purpose"]["canonical_turn1"]["total_estimated_cost"] == .01


def test_error_taxonomy_and_credentials_are_not_audited():
    assert normalize_error("HTTP 429 rate limit") == "PROVIDER_RATE_LIMIT"
    assert normalize_error("LLM_DEADLINE_EXCEEDED") == "DEADLINE_EXCEEDED"
    sanitized = safe_metadata({"api_key": "secret", "Authorization": "Bearer x", "prompt": "private", "ok": 1})
    assert sanitized == {"ok": 1}


def test_latency_percentiles_purpose_and_treatment_isolation():
    attempts = [
        {"treatment_id": "full", "purpose": "canonical_turn1", "provider_model": "deepseek:a", "status": "SUCCESS", "latency_ms": latency, "estimated_cost": .01}
        for latency in (1, 2, 3, 100)
    ] + [{"treatment_id": "context", "purpose": "1x2_context", "provider_model": "deepseek:a", "status": "SUCCESS", "latency_ms": 9, "estimated_cost": .02}]
    report = operational_report(attempts, [], [{"llm_wall_clock_ms": 100, "total_estimated_cost": .03}])
    assert report["by_treatment"]["full"]["attempt_latency"]["p95"] == 100.0
    assert report["by_treatment"]["context"]["provider_attempts"] == 1


def test_context_modes_and_cost_quality_join_are_descriptive_only():
    dashboard = {"by_treatment": {"full": {"total_estimated_cost": 1.0, "provider_success_rate": .9, "attempt_latency": {"p95": 20}},
                                  "context": {"total_estimated_cost": .2, "provider_success_rate": 1.0, "attempt_latency": {"p95": 5}}}}
    reports = {"full": {"integrity": {"eligible_rows": 100}, "predictive": {"log_loss": .8}, "economic": {"roi": .01}},
               "context": {"integrity": {"eligible_rows": 100}, "predictive": {"log_loss": .81}, "economic": {"roi": .02}}}
    joined = cost_quality_join(case5_reports=reports, dashboard=dashboard)
    assert {row["treatment_id"] for row in joined} == {"full", "context"}
    assert all("composite" in row["note"] and "promotion" in row["note"] for row in joined)
