"""Holdout gates must answer "did this help?", not "did it hurt less than X?".

The defect these tests freeze: the artifact shipped as ``READY`` with
``production_allowed=true`` while four of six holdout metrics degraded.  The
gates named ``*_non_degrading`` actually tested ``delta <= tolerance`` (0.01 to
0.05), and ``at_least_two_holdout_metrics_improve`` was satisfied by a
``-2.2e-05`` move in ``brier_1x2`` -- 0.003% relative, unresolvable at n=961.
No interval was computed anywhere.
"""
from __future__ import annotations

import json
import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.domestic_cup_policy_evaluator import (
    PRIMARY_METRICS as DOMESTIC_CUP_PRIMARY_METRICS,
)
from backend.core.prediction.uefa_phase_fit import (
    PRIMARY_METRICS,
    _bootstrap_delta_ci,
    _metrics,
    _row_metrics,
    fit_uefa_phase_artifact,
)
from backend.core.prediction.uefa_phase_policy import (
    UEFA_PHASE_POLICY_VERSION,
    UEFA_REQUIRED_EVIDENCE_GATES,
    artifact_checksum,
    load_uefa_phase_artifact,
)


SAMPLES = 300  # keeps the suite quick; the gate logic is sample-count agnostic


def _row(season, competition, index, phase, hg, ag):
    return {
        "competition_code": competition,
        "season_key": season,
        "event_id": f"{season}-{competition}-{phase}-{index}",
        "occurred_at": "%d-%02d-%02dT12:00:00" % (
            2024 if season == "2024-2025" else 2025,
            9 + index // 90,
            index % 28 + 1,
        ),
        "phase_key": phase,
        "family_key": phase,
        "home_goals": hg,
        "away_goals": ag,
        "result_1x2": "home" if hg > ag else ("away" if ag > hg else "draw"),
        "btts": hg > 0 and ag > 0,
        "over_2_5": hg + ag > 2,
    }


def _homogeneous_rows():
    """Phases are two independent samples of ONE distribution.

    Seeded, so the fixture is deterministic, but the phase sample means differ
    by chance alone.  This is the shape of the shipped artifact: four of six
    metrics moved by ~0.002 and the sample could not say whether that was
    signal or resampling noise.
    """
    rng = random.Random(20260828)
    rows = []
    for season in ("2024-2025", "2025-2026"):
        for competition in ("UCL", "UEL", "UECL"):
            for index in range(120):
                for phase in ("LEAGUE_PHASE", "QUALIFYING_LEG1"):
                    rows.append(_row(
                        season, competition, index, phase,
                        rng.choice((0, 1, 1, 2, 2, 3)),
                        rng.choice((0, 0, 1, 1, 2)),
                    ))
    return rows


def _identical_rows():
    """Phases are byte-identical: the candidate cannot differ from control."""
    rows = []
    for season in ("2024-2025", "2025-2026"):
        for competition in ("UCL", "UEL", "UECL"):
            for phase in ("LEAGUE_PHASE", "QUALIFYING_LEG1"):
                for index in range(120):
                    rows.append(_row(
                        season, competition, index, phase,
                        (index * 3) % 4, (index * 5) % 3,
                    ))
    return rows


def _phase_separated_rows():
    """Phases drawn from clearly different distributions: profiles should win."""
    rows = []
    for season in ("2024-2025", "2025-2026"):
        for competition in ("UCL", "UEL", "UECL"):
            for index in range(120):
                # Home-dominant league phase (mean 2.0 - 0.5)...
                rows.append(_row(
                    season, competition, index, "LEAGUE_PHASE",
                    1 + (index % 3), index % 2,
                ))
                # ...versus an away-leaning qualifying leg (mean 1.0 - 1.5).
                # Kept inside the 0.5-1.5 coefficient bounds on purpose: this
                # fixture must fail only on the evidence gate, never on bounds.
                rows.append(_row(
                    season, competition, index, "QUALIFYING_LEG1",
                    index % 3, 1 + (index % 2),
                ))
    return rows


def _fit(rows):
    return fit_uefa_phase_artifact(rows, bootstrap_samples=SAMPLES)


# --- the core contract -------------------------------------------------------

def test_noise_sized_phase_effect_is_refused_production_authority():
    artifact = _fit(_homogeneous_rows())
    gates = artifact["validation_gates"]
    intervals = artifact["holdout"]["ci95_candidate_minus_control"]
    # The refusal must rest on a real interval that cannot rule out "no
    # improvement", not on a degenerate all-zero one.
    primary = [tuple(intervals[metric]) for metric in PRIMARY_METRICS]
    assert all(high > low for low, high in primary), primary
    assert any(high > 0.0 for _, high in primary), primary
    assert gates["primary_holdout_metrics_improve_significantly"] is False
    assert artifact["production_allowed"] is False
    assert artifact["status"] == "INSUFFICIENT_EVIDENCE"


def test_the_old_tolerance_gates_would_have_passed_the_same_artifact():
    """DISCRIMINATIVE: proves the refusal above comes from the new evidence
    gate, not from the candidate being grossly broken."""
    artifact = _fit(_homogeneous_rows())
    gates = artifact["validation_gates"]
    tolerance_gates = [
        value for key, value in gates.items() if key.endswith("_within_tolerance")
    ]
    assert len(tolerance_gates) == 4
    assert all(tolerance_gates)


def test_a_real_phase_effect_is_granted_production_authority():
    """DISCRIMINATIVE: without this, a gate hardcoded to False also passes."""
    artifact = _fit(_phase_separated_rows())
    gates = artifact["validation_gates"]
    assert gates["primary_holdout_metrics_improve_significantly"] is True
    assert gates["no_holdout_metric_significantly_degrades"] is True
    assert artifact["production_allowed"] is True
    assert artifact["status"] == "READY"


def test_a_candidate_identical_to_control_is_not_called_an_improvement():
    """A degenerate (0.0, 0.0) interval satisfies "<= 0" but proves nothing."""
    artifact = _fit(_identical_rows())
    intervals = artifact["holdout"]["ci95_candidate_minus_control"]
    assert all(tuple(value) == (0.0, 0.0) for value in intervals.values())
    assert artifact["validation_gates"][
        "primary_holdout_metrics_improve_significantly"
    ] is False
    assert artifact["production_allowed"] is False


def test_interval_evidence_is_published_for_every_metric():
    artifact = _fit(_homogeneous_rows())
    intervals = artifact["holdout"]["ci95_candidate_minus_control"]
    assert set(intervals) == set(artifact["holdout"]["delta_candidate_minus_control"])
    for metric, (low, high) in intervals.items():
        point = artifact["holdout"]["delta_candidate_minus_control"][metric]
        assert low <= high
        assert low - 1e-6 <= point <= high + 1e-6, metric


# --- the statistic itself ----------------------------------------------------

def test_noise_delta_straddles_zero_while_a_real_delta_does_not():
    noise = [
        ({"m": 1.0 + (index % 7) * 0.01}, {"m": 1.0 + ((index * 3) % 7) * 0.01})
        for index in range(400)
    ]
    real = [({"m": 1.0}, {"m": 0.5}) for _ in range(400)]
    noise_low, noise_high = _bootstrap_delta_ci(noise, "m", samples=SAMPLES)
    real_low, real_high = _bootstrap_delta_ci(real, "m", samples=SAMPLES)
    assert noise_low < 0.0 < noise_high
    assert real_high <= 0.0


def test_empty_pairs_do_not_manufacture_an_interval():
    assert _bootstrap_delta_ci([], "m", samples=SAMPLES) == (0.0, 0.0)


def test_per_row_refactor_preserves_the_published_aggregate():
    rows = _homogeneous_rows()[:200]

    def selector(row):
        return {
            "p1x2": {"home": 0.5, "draw": 0.2, "away": 0.3},
            "btts": 0.55, "over_2_5": 0.6,
            "goal_means": {"home": 1.6, "away": 1.2},
        }

    # Literal pre-refactor formula: sum over rows, and poisson_nll/goal_mae
    # accumulated over BOTH sides then divided by (n * 2).
    legacy = {}
    for row in rows:
        pred = selector(row)
        outcome = row["result_1x2"]
        legacy["log_loss_1x2"] = legacy.get("log_loss_1x2", 0.0) - math.log(
            max(float(pred["p1x2"][outcome]), 1e-12)
        )
        legacy["brier_1x2"] = legacy.get("brier_1x2", 0.0) + sum(
            (float(p) - float(k == outcome)) ** 2
            for k, p in pred["p1x2"].items()
        )
        legacy["brier_btts"] = legacy.get("brier_btts", 0.0) + (
            float(pred["btts"]) - float(row["btts"])
        ) ** 2
        legacy["brier_over_2_5"] = legacy.get("brier_over_2_5", 0.0) + (
            float(pred["over_2_5"]) - float(row["over_2_5"])
        ) ** 2
        for side in ("home", "away"):
            lam = max(float(pred["goal_means"][side]), 1e-6)
            goals = int(row[f"{side}_goals"])
            legacy["poisson_nll"] = legacy.get("poisson_nll", 0.0) + (
                lam - goals * math.log(lam) + math.lgamma(goals + 1)
            )
            legacy["goal_mae"] = legacy.get("goal_mae", 0.0) + abs(lam - goals)
    expected = {
        key: round(
            value / (len(rows) * (2 if key in {"poisson_nll", "goal_mae"} else 1)),
            6,
        )
        for key, value in legacy.items()
    }
    assert _metrics(rows, selector) == expected


def test_primary_metrics_are_shared_with_the_domestic_cup_gate():
    """Two rollouts must not answer the same question with two statistics."""
    assert tuple(PRIMARY_METRICS) == tuple(DOMESTIC_CUP_PRIMARY_METRICS)


# --- loader refuses authority granted by a validation we no longer trust -----

def _legacy_artifact():
    payload = {
        "policy_version": UEFA_PHASE_POLICY_VERSION,
        "artifact_version": "legacy_v1",
        "status": "READY",
        "production_allowed": True,
        "dataset_fingerprint": "x",
        "training_method": "legacy",
        "training_season": "2024-2025",
        "holdout_season": "2025-2026",
        "minimums": {},
        "validation_gates": {
            "holdout_poisson_nll_non_degrading": True,
            "at_least_two_holdout_metrics_improve": True,
        },
        "holdout": {"delta_candidate_minus_control": {"poisson_nll": 0.001979}},
        "generic_profiles": {},
        "profiles": {},
        "fallback_profiles": {},
    }
    payload["artifact_checksum"] = artifact_checksum(payload)
    return payload


def _write(tmp_path, payload, name="artifact.json"):
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_loader_demotes_an_artifact_without_interval_evidence(tmp_path):
    loaded = load_uefa_phase_artifact(_write(tmp_path, _legacy_artifact()))
    assert loaded["status"] == "INSUFFICIENT_EVIDENCE"
    assert loaded["production_allowed"] is False
    assert "UEFA_PHASE_HOLDOUT_EVIDENCE_GATE_MISSING" in loaded["reason_codes"]
    assert "UEFA_PHASE_HOLDOUT_CI_MISSING" in loaded["reason_codes"]


def test_loader_accepts_an_artifact_carrying_passing_interval_evidence(tmp_path):
    """DISCRIMINATIVE: without this, a loader that always demotes also passes."""
    payload = _legacy_artifact()
    payload["validation_gates"] = {key: True for key in UEFA_REQUIRED_EVIDENCE_GATES}
    payload["holdout"]["ci95_candidate_minus_control"] = {
        metric: [-0.02, -0.005] for metric in PRIMARY_METRICS
    }
    payload["artifact_checksum"] = artifact_checksum(payload)
    loaded = load_uefa_phase_artifact(_write(tmp_path, payload, "ok.json"))
    assert loaded["reason_codes"] == []
    assert loaded["status"] == "READY"
    assert loaded["production_allowed"] is True


def test_a_failing_evidence_gate_is_not_treated_as_evidence(tmp_path):
    payload = _legacy_artifact()
    payload["validation_gates"] = {key: True for key in UEFA_REQUIRED_EVIDENCE_GATES}
    payload["validation_gates"]["primary_holdout_metrics_improve_significantly"] = False
    payload["holdout"]["ci95_candidate_minus_control"] = {
        metric: [-0.02, 0.004] for metric in PRIMARY_METRICS
    }
    payload["artifact_checksum"] = artifact_checksum(payload)
    loaded = load_uefa_phase_artifact(_write(tmp_path, payload, "fail.json"))
    assert loaded["production_allowed"] is False
    assert "UEFA_PHASE_HOLDOUT_EVIDENCE_GATE_MISSING" in loaded["reason_codes"]


def test_shipped_artifact_states_why_it_holds_no_authority():
    loaded = load_uefa_phase_artifact()
    assert loaded["production_allowed"] is False
    assert "UEFA_PHASE_HOLDOUT_CI_MISSING" in loaded["reason_codes"]


# --- the offline holdout must not be mistaken for a pipeline comparison ------

def test_artifact_states_that_the_holdout_control_is_a_constant():
    """The gate compares a phase constant with a competition constant, on rows
    that carry no team identity.  Production multiplies the same factors onto a
    per-match lambda that already knows the teams, so a phase effect which is
    really team composition would be applied twice.  An artifact that does not
    say so invites exactly that misreading."""
    holdout = _fit(_homogeneous_rows())["holdout"]
    assert holdout["control_definition"] == "competition_level_constant"
    assert holdout["candidate_definition"] == "phase_level_constant"
    assert holdout["team_identity_available"] is False
    assert set(holdout["limitations"]) == {
        "UEFA_PHASE_HOLDOUT_IS_CONSTANT_VS_CONSTANT",
        "UEFA_PHASE_HOLDOUT_HAS_NO_TEAM_IDENTITY",
        "UEFA_PHASE_HOLDOUT_IS_NOT_A_PRODUCTION_LAMBDA_COMPARISON",
    }


def test_research_rows_still_carry_no_team_identity():
    """Locks the premise of the limitation above.  If team ids are ever emitted
    into research rows, `team_identity_available` becomes a lie and the
    confound can finally be tested -- both of which must be deliberate."""
    from backend.core.prediction.uefa_phase_fit import reconstruct_sofascore_rows

    rows = reconstruct_sofascore_rows([{
        "competition_code": "UCL", "season_key": "2024-2025",
        "events": [{
            "id": 1, "startTimestamp": 1726689600,  # Sep 2024: league phase
            "status": {"type": "finished"},
            "roundInfo": {"round": 1, "name": "League phase"},
            "homeTeam": {"id": 11}, "awayTeam": {"id": 22},
            "homeScore": {"normaltime": 2}, "awayScore": {"normaltime": 1},
        }],
    }])
    assert rows, "fixture must produce a row"
    assert not any(
        "team" in key for row in rows for key in row
    ), sorted(rows[0])
