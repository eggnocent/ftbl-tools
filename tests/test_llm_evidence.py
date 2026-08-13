import pytest

from backend.core.llm_evidence import (
    EvidenceValidationError,
    build_evidence_snapshot,
    evidence_for_prompt,
    validate_claim_assessment,
)


AS_OF = "2026-08-11T12:00:00+00:00"
EARLIER = "2026-08-11T10:00:00+00:00"
LATER = "2026-08-11T13:00:00+00:00"


def _snapshot(**kwargs):
    specs = [
        {"path": "stats.away.xga", "value": 1.82, "semantic_type": "xga_metric", "source": "sofascore", "observed_at": EARLIER, "already_used_by_python_model": True},
        {"path": "lineup.away.cb", "value": "probable_out", "semantic_type": "lineup_status", "source": "fotmob", "observed_at": EARLIER, "lineup_certainty": "probable", "already_used_by_python_model": False},
        {"path": "schedule.away.last_match", "value": "2026-08-08", "semantic_type": "schedule_metric", "source": "fixture_db", "observed_at": EARLIER},
        {"path": "schedule.away.rest_days", "value": 3, "semantic_type": "fatigue_metric", "category": "derived", "source": "schedule_calculator", "feature_version": "rest_days_v1", "derived_from_paths": ["schedule.away.last_match"], "observed_at": EARLIER, "already_used_by_python_model": True},
        {"path": "odds.ou", "value": {"line": 2.75, "under": 1.91}, "semantic_type": "odds_quote", "source": "1xBet", "observed_at": EARLIER, "already_used_by_python_model": True},
        {"path": "stats.home.xg_missing", "value": None, "semantic_type": "xg_metric", "source": "sofascore", "observed_at": EARLIER},
    ]
    return build_evidence_snapshot(prediction_as_of=AS_OF, evidence_specs=specs, **kwargs)


def _item(snapshot, path):
    return next(item for item in snapshot["items"] if item["path"] == path)


def _payload(snapshot, claim_code="TEAM_DEFENSIVE_WEAKNESS", ids=None, subject="candidate-1"):
    if ids is None:
        ids = [_item(snapshot, "stats.away.xga")["evidence_id"]]
    return {
        "subject_id": subject,
        "evidence_snapshot_id": snapshot["evidence_snapshot_id"],
        "assessment": "support",
        "claims": [{"claim_code": claim_code, "direction": "supports", "evidence_ids": ids}],
        "analysis": "Explanation only.",
    }


def test_valid_evidence_claim_is_snapshot_bound_and_machine_verifiable():
    snapshot = _snapshot()
    result = validate_claim_assessment(_payload(snapshot), subject_id="candidate-1", evidence_snapshot=snapshot, use_case="ou_candidate")
    assert result["policy_eligible"] is True
    assert result["claims"][0]["claim_conflict_status"] == "NONE"
    item = _item(snapshot, "stats.away.xga")
    assert item["value_type"] == "float"
    assert item["snapshot_id"] == snapshot["evidence_snapshot_id"]


def test_invented_evidence_id_fails_closed():
    snapshot = _snapshot()
    with pytest.raises(EvidenceValidationError, match="EVIDENCE_CLAIM_MISMATCH"):
        validate_claim_assessment(_payload(snapshot, ids=["ev_invented"]), subject_id="candidate-1", evidence_snapshot=snapshot, use_case="ou_candidate")


def test_missing_null_evidence_cannot_support_claim():
    snapshot = _snapshot()
    missing = _item(snapshot, "stats.home.xg_missing")["evidence_id"]
    with pytest.raises(EvidenceValidationError, match="EVIDENCE_MISSING"):
        validate_claim_assessment(_payload(snapshot, claim_code="TEAM_ATTACKING_STRENGTH", ids=[missing]), subject_id="candidate-1", evidence_snapshot=snapshot, use_case="ou_candidate")


@pytest.mark.parametrize("field,expected", [("observed_at", "EVIDENCE_LOOKAHEAD_VIOLATION"), ("expires_at", "EVIDENCE_STALE")])
def test_temporal_violations_fail_closed(field, expected):
    spec = {"path": "stats.away.xga", "value": 1.82, "semantic_type": "xga_metric", "source": "sofascore", "observed_at": LATER if field == "observed_at" else EARLIER}
    if field == "expires_at":
        spec[field] = EARLIER
    snapshot = build_evidence_snapshot(prediction_as_of=AS_OF, evidence_specs=[spec])
    with pytest.raises(EvidenceValidationError, match=expected):
        validate_claim_assessment(_payload(snapshot), subject_id="candidate-1", evidence_snapshot=snapshot, use_case="ou_candidate")


def test_historical_unknown_observation_is_not_promoted_to_available_fact():
    snapshot = build_evidence_snapshot(
        prediction_as_of=AS_OF, historical_strict=True,
        evidence_specs=[{"path": "stats.away.xga", "value": 1.82, "semantic_type": "xga_metric", "source": "sofascore"}],
    )
    assert _item(snapshot, "stats.away.xga")["availability_status"] == "unknown"
    with pytest.raises(EvidenceValidationError, match="EVIDENCE_MISSING"):
        validate_claim_assessment(_payload(snapshot), subject_id="candidate-1", evidence_snapshot=snapshot, use_case="ou_candidate")


def test_probable_lineup_is_preserved_as_probable_not_confirmed():
    snapshot = _snapshot()
    lineup = _item(snapshot, "lineup.away.cb")
    assert lineup["lineup_certainty"] == "probable"
    payload = _payload(snapshot, claim_code="LINEUP_AVAILABILITY_RISK", ids=[lineup["evidence_id"]])
    assert validate_claim_assessment(payload, subject_id="candidate-1", evidence_snapshot=snapshot, use_case="ah_candidate")["claims"]


def test_derived_evidence_requires_provenance_and_feature_version():
    snapshot = _snapshot()
    derived = _item(snapshot, "schedule.away.rest_days")
    assert derived["category"] == "derived"
    assert derived["derived_from"]
    bad = build_evidence_snapshot(
        prediction_as_of=AS_OF,
        evidence_specs=[{"path": "derived.fatigue", "value": 3, "semantic_type": "fatigue_metric", "category": "derived", "source": "x", "observed_at": EARLIER}],
    )
    assert _item(bad, "derived.fatigue")["quality_status"] == "invalid"


def test_semantic_mismatch_and_snapshot_mismatch_fail_closed():
    snapshot = _snapshot()
    xg = _item(snapshot, "stats.away.xga")["evidence_id"]
    payload = _payload(snapshot, claim_code="TEAM_ATTACKING_STRENGTH", ids=[xg])
    with pytest.raises(EvidenceValidationError, match="EVIDENCE_CLAIM_MISMATCH"):
        validate_claim_assessment(payload, subject_id="candidate-1", evidence_snapshot=snapshot, use_case="ou_candidate")
    payload = _payload(snapshot)
    payload["evidence_snapshot_id"] = "other"
    with pytest.raises(EvidenceValidationError, match="EVIDENCE_SNAPSHOT_MISMATCH"):
        validate_claim_assessment(payload, subject_id="candidate-1", evidence_snapshot=snapshot, use_case="ou_candidate")


def test_contradictory_evidence_is_retained_and_flagged():
    snapshot = build_evidence_snapshot(prediction_as_of=AS_OF, evidence_specs=[
        {"path": "stats.away.xga", "value": 1.9, "semantic_type": "xga_metric", "source": "s", "observed_at": EARLIER, "conflict_group": "away_defence", "polarity": "weak"},
        {"path": "lineup.away.cb", "value": "returned", "semantic_type": "lineup_status", "source": "f", "observed_at": EARLIER, "conflict_group": "away_defence", "polarity": "strong"},
    ])
    payload = _payload(snapshot)
    claim = validate_claim_assessment(payload, subject_id="candidate-1", evidence_snapshot=snapshot, use_case="ou_candidate")["claims"][0]
    assert claim["claim_conflict_status"] == "CONFLICT_PRESENT"


def test_candidate_mismatch_context_only_and_odds_blind_modes():
    snapshot = _snapshot(mode="context_only", odds_mode="blinded")
    full_snapshot = _snapshot(mode="full", odds_mode="include")
    assert snapshot["evidence_snapshot_id"] != full_snapshot["evidence_snapshot_id"]
    prompt_paths = {item["path"] for item in evidence_for_prompt(snapshot, use_case="ou_candidate")}
    assert "lineup.away.cb" in prompt_paths
    assert "stats.away.xga" not in prompt_paths  # already used by Python
    assert "odds.ou" not in prompt_paths
    with pytest.raises(EvidenceValidationError, match="LLM_CANDIDATE_MISMATCH"):
        validate_claim_assessment(_payload(snapshot, subject="wrong"), subject_id="candidate-1", evidence_snapshot=snapshot, use_case="ou_candidate")


def test_grounded_context_v2_keeps_corroborative_roles_without_exposing_odds():
    from backend.core.llm_evidence import evidence_sufficiency

    snapshot = _snapshot(mode="grounded_context_v2", odds_mode="blinded")
    prompt = evidence_for_prompt(snapshot, use_case="ou_candidate")
    by_path = {item["path"]: item for item in snapshot["items"]}

    assert by_path["stats.away.xga"]["model_usage_role"] == "CORROBORATIVE_MODEL_INPUT"
    assert by_path["lineup.away.cb"]["model_usage_role"] == "NOVEL_CONTEXT"
    assert by_path["odds.ou"]["model_usage_role"] == "ECONOMIC_HIDDEN"
    assert by_path["stats.home.xg_missing"]["model_usage_role"] == "UNAVAILABLE"
    assert "odds.ou" not in {item["path"] for item in prompt}
    assert not any(item.get("semantic_type") == "odds_quote" for item in prompt)
    sufficiency = evidence_sufficiency(snapshot, use_case="ou_candidate")
    assert sufficiency["provider_eligible"] is True
    assert sufficiency["novel_evidence_count"] == 1
    assert sufficiency["corroborative_evidence_count"] >= 2
    assert sufficiency["mutation_cap_basis"] == "NOVEL_CONTEXT_PRESENT"


def test_grounded_context_v2_corroborative_only_is_eligible_with_two_semantics():
    from backend.core.llm_evidence import evidence_sufficiency

    snapshot = build_evidence_snapshot(
        prediction_as_of=AS_OF, mode="grounded_context_v2", odds_mode="blinded",
        evidence_specs=[
            {"path": "stats.home.xg", "value": 1.5, "semantic_type": "xg_metric", "source": "team_stats", "observed_at": EARLIER, "already_used_by_python_model": True},
            {"path": "stats.away.xga", "value": 1.4, "semantic_type": "xga_metric", "source": "team_stats", "observed_at": EARLIER, "already_used_by_python_model": True},
        ],
    )
    sufficiency = evidence_sufficiency(snapshot, use_case="1x2_context")
    assert sufficiency == {
        "provider_eligible": True,
        "reason": None,
        "grounded_evidence_count": 2,
        "novel_evidence_count": 0,
        "corroborative_evidence_count": 2,
        "evidence_categories": ["xg_metric", "xga_metric"],
        "mutation_cap_basis": "CORROBORATIVE_ONLY",
        "evidence_regime": "corroborative_only",
    }


def test_grounded_context_v2_rejects_one_semantic_category_and_pit_invalid_items():
    from backend.core.llm_evidence import evidence_sufficiency

    one_category = build_evidence_snapshot(
        prediction_as_of=AS_OF, mode="grounded_context_v2", odds_mode="blinded",
        evidence_specs=[
            {"path": "stats.home.xg", "value": 1.5, "semantic_type": "xg_metric", "source": "s", "observed_at": EARLIER, "already_used_by_python_model": True},
            {"path": "stats.away.xg", "value": 1.2, "semantic_type": "xg_metric", "source": "s", "observed_at": EARLIER, "already_used_by_python_model": True},
        ],
    )
    assert evidence_sufficiency(one_category, use_case="1x2_context")["provider_eligible"] is False
    assert evidence_sufficiency(one_category, use_case="1x2_context")["reason"] == "EVIDENCE_INSUFFICIENT_CATEGORIES"

    pit_invalid = build_evidence_snapshot(
        prediction_as_of=AS_OF, mode="grounded_context_v2", odds_mode="blinded",
        evidence_specs=[
            {"path": "stats.home.xg", "value": 1.5, "semantic_type": "xg_metric", "source": "s", "observed_at": LATER, "already_used_by_python_model": True},
            {"path": "stats.away.xga", "value": 1.2, "semantic_type": "xga_metric", "source": "s", "observed_at": LATER, "already_used_by_python_model": True},
        ],
    )
    assert evidence_sufficiency(pit_invalid, use_case="1x2_context")["provider_eligible"] is False
    assert evidence_for_prompt(pit_invalid, use_case="1x2_context") == []


def test_old_context_only_contract_remains_strictly_novel_only():
    old = _snapshot(mode="context_only", odds_mode="blinded")
    assert "stats.away.xga" not in {item["path"] for item in evidence_for_prompt(old, use_case="1x2_context")}
    assert old["mode"] == "context_only"
