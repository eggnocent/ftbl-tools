"""V3.2-512 mirrors production inputs without production authority."""
from __future__ import annotations

import copy
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.deepseek_compact_candidate import candidate_identity_for_cap, load_compact_candidate_config
from backend.models.database import Base, EvaluationTreatment, LLMV32ShadowObservation, Match
from backend.services.deepseek_v32_shadow_service import (
    collect_v32_shadow_observation,
    shadow_observation_id,
)
from backend.tools.report_deepseek_v32_shadow_collection import build_shadow_collection_report


V32_ID = "4211183af9572ad44224584b209c4e1629143a89d822d8247b85f30b98d63f2f"


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    identity = candidate_identity_for_cap(load_compact_candidate_config(), 512)
    assert identity["treatment_id"] == V32_ID
    session.add(EvaluationTreatment(
        treatment_id=V32_ID, identity_json=identity, state="SHADOW",
        approved_treatment_id=None, kill_switch_active=False,
        promotion_decision="NO_CHANGE",
    ))
    for match_id in (1, 2):
        session.add(Match(
            id=match_id, home_team=f"Home {match_id}", away_team=f"Away {match_id}",
            league="Test League", status="scheduled",
        ))
    session.commit()
    try:
        yield session
    finally:
        session.close()


def _item(evidence_id: str, path: str, semantic: str, value, *, role="CORROBORATIVE_MODEL_INPUT"):
    return {
        "evidence_id": evidence_id, "path": path, "semantic_type": semantic,
        "category": "raw", "value": value, "availability_status": "available",
        "quality_status": "valid", "observed_at": "2026-08-12T09:00:00+00:00",
        "valid_at": "2026-08-12T09:00:00+00:00", "expires_at": None,
        "model_usage_role": role,
    }


def _snapshot(snapshot_id="snapshot-1", *, enough=True):
    items = [_item("home-xg", "stats.home.xg", "xg_metric", 1.3)]
    if enough:
        items.append(_item("away-rest", "schedule.away.rest", "fatigue_metric", 4))
    return {
        "evidence_snapshot_id": snapshot_id,
        "prediction_as_of": "2026-08-12T10:00:00+00:00",
        "feature_snapshot_version": "prediction_features_v1",
        "mode": "grounded_context_v2", "odds_mode": "blinded", "items": items,
        "prompt_evidence_ids": [item["evidence_id"] for item in items],
        "raw_evidence_items": [item["evidence_id"] for item in items],
        "derived_evidence_items": [], "context_only_items": [],
    }


def _request(*, prediction_id="prediction-a", match_id=1, snapshot=None, assignment="CONTROL"):
    production = {
        "probabilities": {"home": 0.50, "draw": 0.28, "away": 0.22},
        "best_bet": {"market": "1x2", "selection": "Home"},
        "economics": {"edge": 0.08},
    }
    return {
        "prediction_id": prediction_id, "match_id": match_id,
        "evidence_snapshot": snapshot or _snapshot(),
        "candidate": {
            "subject_id": f"{prediction_id}:1x2", "market": "1x2_context",
            "selection": "Home", "python_probabilities": production["probabilities"],
        },
        "production_assignment": assignment,
        "production_result": production,
        "v2_assessment": None,
    }


def _valid_runner(request, **_kwargs):
    snapshot = request["evidence_snapshot"]
    payload = {
        "assessment": "support", "target_outcome": "Home",
        "claims": [{
            "claim_type": "TEAM_ATTACKING_STRENGTH", "subject": "home",
            "evidence_ids": ["home-xg"], "direction": "supports",
        }],
    }
    return {
        "validation_status": "VALID", "raw": payload, "provider_payload": payload,
        "evidence_composition": {
            "provider_eligible": True, "evidence_regime": "corroborative_only",
            "evidence_categories": ["fatigue_metric", "xg_metric"],
        },
        "provider_runtime": {
            "provider": "deepseek", "response_model": "deepseek-v4-flash",
            "system_fingerprint": "fp-test", "finish_reason": "stop",
            "completion_tokens": 121, "latency_ms": 900,
            "physical_request": {"max_tokens": 512, "thinking_type": "disabled"},
        },
        "runtime_identity": {"provider": "deepseek", "actual_model": "deepseek-v4-flash"},
        "treatment_id": V32_ID, "research_only": True, "production_effect": False,
        "evidence_snapshot_id": snapshot["evidence_snapshot_id"],
    }


def test_research_policy_skip_is_not_classified_as_provider_failure(db):
    def policy_skip_runner(_request, **_kwargs):
        return {
            "validation_status": "V32_RESEARCH_SHADOW_ONLY_REQUIRED",
            "raw": {"assessment": "unavailable", "claims": []},
            "provider_runtime": {
                "status": "V32_RESEARCH_SHADOW_ONLY_REQUIRED",
                "detail": "production assignment is forbidden",
            },
            "research_only": True,
            "production_effect": False,
        }

    row = collect_v32_shadow_observation(
        db,
        request=_request(prediction_id="policy-skip", match_id=1),
        assessment_runner=policy_skip_runner,
    )

    assert row.status == "SKIPPED_GOVERNANCE"
    assert row.skip_reason == "V32_RESEARCH_SHADOW_ONLY_REQUIRED"
    assert row.error_detail == "production assignment is forbidden"
    assert row.production_effect == "NONE"


def test_control_can_run_shadow_without_mutating_production(db):
    request = _request()
    before = copy.deepcopy(request["production_result"])
    row = collect_v32_shadow_observation(db, request=request, assessment_runner=_valid_runner)

    assert request["production_result"] == before
    assert row.production_assignment == "CONTROL"
    assert row.production_effect == "NONE"
    assert row.shadow_only is True
    assert row.status == "VALID"


def test_v2_canary_remains_authority_and_pair_is_observational(db):
    request = _request(prediction_id="prediction-canary", assignment="CANARY")
    request["v2_assessment"] = {
        "validation_status": "VALID", "assessment": "support", "target_outcome": "Home",
    }
    before = copy.deepcopy(request["production_result"])
    row = collect_v32_shadow_observation(db, request=request, assessment_runner=_valid_runner)

    assert request["production_result"] == before
    assert row.v2_pair_json["v2_valid"] is True
    assert row.production_effect == "NONE"


def test_shadow_failure_does_not_affect_production(db):
    request = _request(prediction_id="prediction-failure")
    before = copy.deepcopy(request["production_result"])

    def failed(_request, **_kwargs):
        return {
            "validation_status": "PROVIDER_TIMEOUT", "raw": {"assessment": "unavailable", "claims": []},
            "provider_runtime": {"status": "PROVIDER_TIMEOUT", "latency_ms": 1500},
            "treatment_id": V32_ID, "production_effect": False,
        }

    row = collect_v32_shadow_observation(db, request=request, assessment_runner=failed)
    assert request["production_result"] == before
    assert row.status == "PROVIDER_FAILURE"
    assert row.production_effect == "NONE"


def test_evidence_insufficient_skips_provider(db):
    calls = 0

    def forbidden(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("provider must not run")

    row = collect_v32_shadow_observation(
        db, request=_request(prediction_id="prediction-skip", snapshot=_snapshot(enough=False)),
        assessment_runner=forbidden,
    )
    assert calls == 0
    assert row.status == "SKIPPED_EVIDENCE"


def test_pit_invalid_evidence_skips_provider(db):
    snapshot = _snapshot()
    snapshot["items"][0]["observed_at"] = "2026-08-12T12:00:00+00:00"
    calls = 0

    def forbidden(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("provider must not run")

    row = collect_v32_shadow_observation(
        db, request=_request(prediction_id="prediction-pit", snapshot=snapshot),
        assessment_runner=forbidden,
    )
    assert calls == 0
    assert row.status == "SKIPPED_EVIDENCE"
    assert row.skip_reason == "EVIDENCE_LOOKAHEAD_VIOLATION"


def test_unsafe_remaining_budget_skips_shadow_without_provider(db):
    budget = SimpleNamespace(
        status="ACTIVE", absolute_deadline=datetime.now(timezone.utc) + timedelta(seconds=10),
        calls_started=0, logical_calls_started=0,
        config=SimpleNamespace(
            estimated_request_s=15, max_total_calls=6, canonical_reserved_slots=1,
            max_logical_calls=4,
        ),
    )
    calls = 0

    def forbidden(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("provider must not run")

    row = collect_v32_shadow_observation(
        db, request=_request(prediction_id="prediction-budget"), budget=budget,
        assessment_runner=forbidden,
    )
    assert calls == 0
    assert row.status == "SKIPPED_BUDGET"
    assert row.production_effect == "NONE"


def test_stage_expiry_is_budget_skip_not_invalid_json(db):
    def runner(*_args, **_kwargs):
        return {'validation_status': 'LLM_STAGE_DEADLINE_EXCEEDED',
                'provider_runtime': {'status': 'LLM_STAGE_DEADLINE_EXCEEDED', 'physical_request': {}},
                'raw': {'assessment': 'unavailable', 'claims': []}}
    row = collect_v32_shadow_observation(db, request=_request(), assessment_runner=runner)
    assert row.status == 'SKIPPED_BUDGET'
    assert row.skip_reason == 'LLM_STAGE_DEADLINE_EXCEEDED'
    assert row.schema_valid is None and row.semantic_valid is None


def test_shadow_preflight_uses_stage_deadline(db):
    now = datetime.now(timezone.utc)
    budget = SimpleNamespace(status='ACTIVE', absolute_deadline=now+timedelta(seconds=30),
        deadline_for=lambda **_: now-timedelta(seconds=1), calls_started=1, logical_calls_started=1,
        config=SimpleNamespace(estimated_request_s=10, max_total_calls=6, canonical_reserved_slots=1, max_logical_calls=4))
    row = collect_v32_shadow_observation(db, request=_request(), budget=budget,
        assessment_runner=lambda *_a, **_kw: pytest.fail('expired stage must not call provider'))
    assert row.status == 'SKIPPED_BUDGET'
    assert row.skip_reason == 'PROBE_SKIPPED_DEADLINE_HEADROOM'


def test_temporally_expired_budget_skips_shadow_without_provider_failure(db):
    budget = SimpleNamespace(
        status="KICKOFF_DEADLINE_EXPIRED", temporal_status="KICKOFF_DEADLINE_EXPIRED",
        absolute_deadline=datetime.now(timezone.utc) - timedelta(seconds=1),
        calls_started=0, logical_calls_started=0,
        config=SimpleNamespace(
            estimated_request_s=15, max_total_calls=6, canonical_reserved_slots=1,
            max_logical_calls=4,
        ),
    )
    calls = 0

    def forbidden(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("provider must not run")

    row = collect_v32_shadow_observation(
        db, request=_request(prediction_id="prediction-temporal"), budget=budget,
        assessment_runner=forbidden,
    )
    assert calls == 0
    assert row.status == "SKIPPED_TEMPORAL_DEADLINE"
    assert row.skip_reason == "KICKOFF_DEADLINE_EXPIRED"


def test_same_prediction_is_idempotent_but_new_run_same_match_is_new_observation(db):
    first = collect_v32_shadow_observation(db, request=_request(), assessment_runner=_valid_runner)
    retry = collect_v32_shadow_observation(db, request=_request(), assessment_runner=_valid_runner)
    second_run = collect_v32_shadow_observation(
        db, request=_request(prediction_id="prediction-b"), assessment_runner=_valid_runner,
    )

    assert first.id == retry.id
    assert first.observation_id == shadow_observation_id("prediction-a")
    assert second_run.id != first.id
    assert db.query(LLMV32ShadowObservation).count() == 2


def test_different_snapshot_never_reuses_old_observation(db):
    calls = []

    def runner(request, **kwargs):
        calls.append(request["evidence_snapshot"]["evidence_snapshot_id"])
        return _valid_runner(request, **kwargs)

    collect_v32_shadow_observation(db, request=_request(), assessment_runner=runner)
    collect_v32_shadow_observation(
        db, request=_request(prediction_id="prediction-b", snapshot=_snapshot("snapshot-2")),
        assessment_runner=runner,
    )
    assert calls == ["snapshot-1", "snapshot-2"]
    assert db.query(LLMV32ShadowObservation).count() == 2


def test_report_counts_observations_unique_matches_and_filters_exact_treatment(db):
    collect_v32_shadow_observation(db, request=_request(), assessment_runner=_valid_runner)
    collect_v32_shadow_observation(
        db, request=_request(prediction_id="prediction-b"), assessment_runner=_valid_runner,
    )
    collect_v32_shadow_observation(
        db, request=_request(prediction_id="prediction-c", match_id=2, snapshot=_snapshot("snapshot-2")),
        assessment_runner=_valid_runner,
    )
    # Foreign treatment row must never contaminate the exact V3.2 report.
    db.add(LLMV32ShadowObservation(
        observation_id="f" * 64, prediction_id="foreign", match_id=1,
        treatment_id="e" * 64, collection_version="foreign", evidence_snapshot_id="foreign",
        eligible=True, status="VALID", production_assignment="CONTROL",
        production_effect="NONE", shadow_only=True, schema_valid=True,
        semantic_valid=True, evidence_valid=True, pit_valid=True, odds_leakage=False,
        physical_max_tokens=512, created_at=datetime.utcnow(),
    ))
    db.commit()

    report = build_shadow_collection_report(db)
    assert report["treatment_id"] == V32_ID
    assert report["total_observations"] == 3
    assert report["unique_matches"] == 2
    assert report["eligible_observations"] == 3
    assert report["success"] == 3
    assert report["recommendation"] == "KEEP_V2"


def test_observation_has_no_production_economic_output_columns(db):
    row = collect_v32_shadow_observation(db, request=_request(), assessment_runner=_valid_runner)
    forbidden = {"best_bet", "stake", "fair_odds", "expected_return", "edge", "price_edge"}
    assert forbidden.isdisjoint(row.__table__.columns.keys())
    assert row.production_effect == "NONE"


def test_raised_policy_skip_is_not_provider_failure(db):
    def denied(*args, **kwargs):
        raise ValueError('V32_RESEARCH_SHADOW_ONLY_REQUIRED')
    row=collect_v32_shadow_observation(db, request=_request(), assessment_runner=denied)
    assert row.status=='SKIPPED_GOVERNANCE'
