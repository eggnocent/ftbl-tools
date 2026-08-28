"""venue_blend is a structural fact, never a fitted coefficient.

The defect these tests freeze: ``venue_blend`` was fitted in ``_profile`` from
the *same* ``shrunk_means`` that already produce ``lambda_factors``, so it was a
second encoding of one home-away gap.  Runtime applies the blend *before* the
factors, compressing that gap twice -- while the fitter's own holdout evaluated
the factors alone.  Production therefore ran a transform nobody had validated.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.uefa_phase_fit import _profile
from backend.core.prediction.uefa_phase_policy import (
    UEFA_PHASE_POLICY_VERSION,
    DEFAULT_ARTIFACT_PATH,
    artifact_checksum,
    load_uefa_phase_artifact,
    resolve_uefa_phase_policy,
)
from backend.core.prediction.uefa_phase_rollout import paired_uefa_lambdas


NOW = datetime(2026, 8, 26, 12, 0)
BASE_LAMBDA = {"home": 1.60, "away": 1.20}


def _artifact(venue_blend: float = 0.9):
    """A profile that still carries a fitted blend, to prove runtime ignores it."""
    payload = {
        "policy_version": UEFA_PHASE_POLICY_VERSION,
        "artifact_version": "uefa_phase_venue_blend_test_v1",
        "dataset_fingerprint": "test",
        "training_method": "fixture",
        "training_season": "2024-2025",
        "holdout_season": "2025-2026",
        "minimums": {},
        "validation_gates": {},
        "production_allowed": True,
        "status": "READY",
        "generic_profiles": {},
        "profiles": {},
        "fallback_profiles": {
            "ALL:KNOCKOUT_LEG1": {
                "eligible": True,
                "venue_blend": venue_blend,
                "lambda_factors": {"home": 0.8812, "away": 1.1608},
            },
            "ALL:FINAL_NEUTRAL": {
                "eligible": True,
                "structural_only": True,
                "venue_blend": 1.0,
                "lambda_factors": {"home": 1.0, "away": 1.0},
            },
        },
    }
    payload["artifact_checksum"] = artifact_checksum(payload)
    payload["computed_checksum"] = payload["artifact_checksum"]
    return payload


def _state(**overrides):
    value = {
        "competition_code": "UCL",
        "season_key": "2026-2027",
        "stage_code": "KNOCKOUT_PHASE",
        "round_code": "ROUND_OF_16",
        "match_format": "TWO_LEG",
        "leg_number": 1,
        "neutral_site": False,
        "resolution_status": "READY",
        "prediction_eligible": True,
        "evidence_mode": "FORWARD_PIT",
    }
    value.update(overrides)
    return value


def _resolve(state, artifact=None):
    return resolve_uefa_phase_policy(
        state,
        artifact if artifact is not None else _artifact(),
        kickoff_at=NOW + timedelta(days=1),
        captured_at=NOW,
    )


def _published(policy):
    return paired_uefa_lambdas(BASE_LAMBDA, {"candidate_policy": policy.to_dict()})["phase"]


def _factors_only(factors):
    return {
        side: round(BASE_LAMBDA[side] * float(factors[side]), 3)
        for side in ("home", "away")
    }


# --- the core contract -------------------------------------------------------

def test_non_neutral_fixture_ignores_a_fitted_venue_blend():
    """DISCRIMINATIVE: merely zeroing the shipped artifact would also pass the
    other tests while leaving the read path open for the next refit."""
    policy = _resolve(_state(), _artifact(venue_blend=0.9))
    assert policy.status == "ACTIVE"
    assert policy.venue_blend == 0.0


def test_published_lambda_equals_the_transform_the_fitter_evaluated():
    policy = _resolve(_state(), _artifact(venue_blend=0.9))
    assert _published(policy) == _factors_only(policy.lambda_factors)


def test_double_counted_blend_would_have_flipped_the_favourite():
    """Premise lock: the defect was a sign flip, not a rounding difference."""
    factors = {"home": 0.8812, "away": 1.1608}
    intended = _factors_only(factors)
    defective = paired_uefa_lambdas(
        BASE_LAMBDA, {"candidate_policy": {"venue_blend": 0.8449, "lambda_factors": factors}},
    )["phase"]
    assert intended["home"] > intended["away"]
    assert defective["home"] < defective["away"]
    assert round(defective["away"] - defective["home"], 3) >= 0.30


# --- structural neutrality still works --------------------------------------

def test_provider_observed_neutral_site_opens_the_blend():
    policy = _resolve(_state(neutral_site=True), _artifact(venue_blend=0.0))
    assert policy.venue_blend == 1.0
    # A neutral site removes the *venue* asymmetry; both sides start from the
    # shared mean.  Any remaining home/away difference is the phase effect in
    # lambda_factors, which is a separate signal and must survive untouched.
    neutral = (BASE_LAMBDA["home"] + BASE_LAMBDA["away"]) / 2.0
    published = _published(policy)
    assert published == {
        side: round(neutral * float(policy.lambda_factors[side]), 3)
        for side in ("home", "away")
    }


def test_neutral_site_equalises_lambda_when_the_phase_effect_is_symmetric():
    artifact = _artifact(venue_blend=0.0)
    artifact["fallback_profiles"]["ALL:KNOCKOUT_LEG1"]["lambda_factors"] = {
        "home": 1.0, "away": 1.0,
    }
    artifact["artifact_checksum"] = artifact_checksum(artifact)
    artifact["computed_checksum"] = artifact["artifact_checksum"]
    published = _published(_resolve(_state(neutral_site=True), artifact))
    assert published["home"] == published["away"]


def test_final_is_neutral_even_without_a_provider_flag():
    policy = _resolve(_state(
        stage_code="KNOCKOUT_PHASE",
        round_code="FINAL",
        match_format="SINGLE_LEG_FINAL",
        leg_number=None,
        neutral_site=None,
    ))
    assert policy.phase_key == "FINAL_NEUTRAL"
    assert policy.venue_blend == 1.0


def test_unknown_neutrality_stays_closed():
    """Fail-closed: absent evidence is not evidence of a neutral venue."""
    policy = _resolve(_state(neutral_site=None), _artifact(venue_blend=0.9))
    assert policy.venue_blend == 0.0


# --- guards against the defect being reintroduced ----------------------------

def test_fitter_never_emits_a_fitted_venue_blend():
    rows = [
        {
            "result_1x2": "away", "btts": 1, "over_2_5": 1,
            "home_goals": 0.6, "away_goals": 2.4,
        }
        for _ in range(200)
    ]
    baseline = {
        "goal_means": {"home": 1.70, "away": 1.15},
        "one_x_two_prior": {"home": 46.0, "draw": 26.0, "away": 28.0},
        "btts_rate": 0.50,
        "over_2_5_rate": 0.52,
    }
    profile = _profile(rows, baseline, eligible=True, sample_source="TEST")
    # The sample inverts the baseline home-away gap, which is exactly the shape
    # the old estimator turned into a large blend.
    assert profile["venue_blend"] == 0.0
    assert profile["lambda_factors"]["home"] < 1.0 < profile["lambda_factors"]["away"]


def test_shipped_artifact_carries_no_fitted_venue_blend():
    payload = json.loads(DEFAULT_ARTIFACT_PATH.read_text(encoding="utf-8"))
    offenders = {
        f"{bucket}/{key}": profile["venue_blend"]
        for bucket in ("profiles", "fallback_profiles")
        for key, profile in (payload.get(bucket) or {}).items()
        if profile.get("structural_only") is not True
        and float(profile.get("venue_blend") or 0.0) != 0.0
    }
    assert offenders == {}


def test_shipped_artifact_runtime_matches_fitted_transform_for_every_profile():
    # Deliberately status-agnostic: the transform must agree with the fitted
    # coefficients whether or not the artifact currently holds authority.
    artifact = load_uefa_phase_artifact()
    checked = 0
    for bucket in ("profiles", "fallback_profiles"):
        for key, profile in (artifact.get(bucket) or {}).items():
            if profile.get("structural_only") is True or not profile.get("eligible"):
                continue
            published = paired_uefa_lambdas(
                BASE_LAMBDA, {"candidate_policy": profile},
            )["phase"]
            assert published == _factors_only(profile["lambda_factors"]), key
            checked += 1
    assert checked >= 15, checked


def test_documented_checksum_matches_the_shipped_artifact():
    """The rollout doc tells reviewers to compare checksums, so a doc that
    silently drifts breaks the review it exists to enable."""
    doc = (
        DEFAULT_ARTIFACT_PATH.parents[1]
        / "docs" / "uefa_phase_policy_rollout.md"
    ).read_text(encoding="utf-8")
    artifact = load_uefa_phase_artifact()
    assert artifact["computed_checksum"] in doc
    assert str(artifact["artifact_version"]) in doc
