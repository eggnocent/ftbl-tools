"""Shared fixtures.

Kept free of autouse fixtures on purpose: nothing here may change the behaviour
of a test that does not ask for it.
"""
from __future__ import annotations

import json

import pytest

from backend.core.prediction.uefa_phase_policy import (
    DEFAULT_ARTIFACT_PATH,
    UEFA_PRIMARY_HOLDOUT_METRICS,
    UEFA_REQUIRED_EVIDENCE_GATES,
    artifact_checksum,
)


@pytest.fixture
def ready_uefa_artifact(tmp_path, monkeypatch):
    """A UEFA artifact that holds production authority, isolated from the repo.

    Operator machinery -- rollout grants, migration seeding, health reporting --
    must be testable without depending on whether the *shipped* model currently
    passes its holdout evidence gate.  Reading
    ``config/uefa_phase_policy_v1.json`` directly coupled those tests to a
    production data file, so an honest demotion of that artifact surfaced as a
    regression in unrelated code.

    The fixture starts from the shipped profiles (so the shape stays realistic)
    and grants it the interval evidence a future validated refit would carry.
    """
    payload = json.loads(DEFAULT_ARTIFACT_PATH.read_text(encoding="utf-8"))
    payload["status"] = "READY"
    payload["production_allowed"] = True
    payload["reason_codes"] = []
    payload["artifact_version"] = "uefa_phase_test_ready_v1"
    gates = dict(payload.get("validation_gates") or {})
    gates.update({key: True for key in UEFA_REQUIRED_EVIDENCE_GATES})
    payload["validation_gates"] = gates
    holdout = dict(payload.get("holdout") or {})
    holdout["ci95_candidate_minus_control"] = {
        metric: [-0.021, -0.004] for metric in UEFA_PRIMARY_HOLDOUT_METRICS
    }
    payload["holdout"] = holdout
    payload["artifact_checksum"] = artifact_checksum(payload)
    path = tmp_path / "uefa_phase_policy_ready.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("UEFA_PHASE_POLICY_ARTIFACT", str(path))
    return path
