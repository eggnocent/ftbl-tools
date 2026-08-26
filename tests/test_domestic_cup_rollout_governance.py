from datetime import datetime
import hashlib
import json
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.domestic_cup_policy import (
    DOMESTIC_CUP_POLICY_CHECKSUM,
    DOMESTIC_CUP_POLICY_VERSION,
)
from backend.models.database import (
    Base,
    DomesticCupEvidenceRun,
    DomesticCupRolloutEvent,
)
from backend.services.domestic_cup_policy_service import (
    apply_rollout_change,
    load_rollout_authority,
    plan_rollout_change,
)


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)()


def _evidence_run(db, *, strength_ready: bool = True):
    report = {
        "status": "CANARY_READY",
        "artifact_versions": {
            "strength": "strength-forward-v1",
            "match_state": "state-forward-v1",
        },
        "components": {
            "strength": {
                "eligible_for_canary": strength_ready,
                "eligible_for_full": False,
            },
            "match_state": {
                "eligible_for_canary": False,
                "eligible_for_full": False,
            },
            "joint": {
                "eligible_for_canary": False,
                "eligible_for_full": False,
            },
        },
    }
    checksum = hashlib.sha256(
        json.dumps(report, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    row = DomesticCupEvidenceRun(
        run_id="forward-run-1",
        cycle_key="cycle-1",
        policy_version=DOMESTIC_CUP_POLICY_VERSION,
        policy_checksum=DOMESTIC_CUP_POLICY_CHECKSUM,
        status="CANARY_READY",
        report_json=report,
        report_checksum=checksum,
        gate_json=report["components"],
        reason_codes_json=[],
        started_at=datetime(2026, 8, 26, 12, 0),
        finished_at=datetime(2026, 8, 26, 12, 1),
    )
    db.add(row)
    db.commit()
    return row


def test_promotion_requires_matching_persisted_evidence_and_is_manual():
    db = _db()

    blocked = plan_rollout_change(
        db,
        component="strength",
        target_state="CANARY",
        canary_percent=5,
        evidence_run_id=None,
        operator_reason="start bounded rollout",
        actor="operator",
    )
    assert blocked["allowed"] is False
    assert "EVIDENCE_RUN_REQUIRED" in blocked["reason_codes"]

    evidence = _evidence_run(db)
    event = apply_rollout_change(
        db,
        component="strength",
        target_state="CANARY",
        canary_percent=5,
        evidence_run_id=evidence.run_id,
        operator_reason="start bounded rollout",
        actor="operator",
    )
    authority = load_rollout_authority(db)

    assert event.target_state == "CANARY"
    assert authority["strength"]["state"] == "CANARY"
    assert authority["strength"]["canary_percent"] == 5.0
    assert authority["strength"]["artifact_versions"] == {
        "strength": "strength-forward-v1",
        "match_state": "state-forward-v1",
    }
    assert authority["strength"]["evidence_run_id"] == evidence.run_id
    assert authority["match_state"]["state"] == "SHADOW"


def test_demotion_never_requires_evidence():
    db = _db()
    event = apply_rollout_change(
        db,
        component="joint",
        target_state="KILLED",
        canary_percent=0,
        evidence_run_id=None,
        operator_reason="safety rollback",
        actor="monitor",
        automatic=True,
    )

    assert event.target_state == "KILLED"
    assert load_rollout_authority(db)["joint"]["state"] == "KILLED"


def test_legacy_rollout_authority_is_quarantined_from_current_policy():
    db = _db()
    db.add(DomesticCupRolloutEvent(
        event_id="legacy-full-strength",
        component="strength",
        previous_state="CANARY",
        target_state="FULL",
        canary_percent=0.0,
        evidence_run_id=None,
        evidence_checksum=None,
        policy_checksum="0" * 64,
        artifact_versions_json={"strength": "legacy-strength-v1"},
        operator_reason="historical v1 rollout",
        actor="legacy-operator",
        automatic=False,
        created_at=datetime(2026, 8, 26, 12, 0),
    ))
    db.commit()

    authority = load_rollout_authority(db)

    assert authority["strength"]["state"] == "SHADOW"
    assert authority["strength"]["policy_checksum"] == (
        DOMESTIC_CUP_POLICY_CHECKSUM
    )
    assert authority["strength"]["event_id"] is None


def test_v2_rollout_event_identity_cannot_collide_with_legacy_policy_event():
    db = _db()
    identity_material = {
        "component": "strength",
        "previous_state": "SHADOW",
        "target_state": "SHADOW",
        "canary_percent": 0.0,
        "evidence_run_id": None,
        "evidence_checksum": None,
        "artifact_versions": {},
        "operator_reason": "policy rebase",
        "actor": "operator",
        "automatic": False,
    }
    legacy_event_id = hashlib.sha256(json.dumps(
        identity_material, sort_keys=True, separators=(",", ":"), default=str,
    ).encode()).hexdigest()
    db.add(DomesticCupRolloutEvent(
        event_id=legacy_event_id,
        component="strength",
        previous_state="SHADOW",
        target_state="SHADOW",
        canary_percent=0.0,
        evidence_run_id=None,
        evidence_checksum=None,
        policy_checksum="0" * 64,
        artifact_versions_json={},
        operator_reason="policy rebase",
        actor="operator",
        automatic=False,
        created_at=datetime(2026, 8, 26, 12, 0),
    ))
    db.commit()

    event = apply_rollout_change(
        db,
        component="strength",
        target_state="SHADOW",
        canary_percent=0,
        evidence_run_id=None,
        operator_reason="policy rebase",
        actor="operator",
    )

    assert event.policy_checksum == DOMESTIC_CUP_POLICY_CHECKSUM
    assert event.event_id != legacy_event_id
    assert db.query(DomesticCupRolloutEvent).count() == 2


def test_automatic_kill_keeps_the_triggering_evidence_link():
    db = _db()
    evidence = _evidence_run(db)

    event = apply_rollout_change(
        db,
        component="strength",
        target_state="KILLED",
        canary_percent=0,
        evidence_run_id=evidence.run_id,
        operator_reason="automatic regression kill",
        actor="evidence-monitor",
        automatic=True,
    )

    assert event.evidence_run_id == evidence.id
    assert event.evidence_checksum == evidence.report_checksum
