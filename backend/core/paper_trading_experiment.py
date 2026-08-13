"""Paper-only bounded DeepSeek influence, isolated from production authority.

The LLM supplies only a validated categorical context assessment.  Python owns
probability normalization, state reweighting, settlement-aware economics,
selection, and the flat unit-risk convention used by existing evaluators.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Mapping

from backend.core.deepseek_compliance import startup_validation
from backend.core.eval.deepseek_case5 import canonical_treatment
from backend.core.llm_evidence import CLAIM_REGISTRY_VERSION
from backend.core.llm_bounded_influence import (
    bounded_probability_adjustment as _canonical_bounded_probability_adjustment,
    normalise_probabilities,
    reweight_margin_distribution as _canonical_reweight_margin_distribution,
    run_bounded_influence,
)


PAPER_MODE = "paper_full_experimental"
PAPER_POLICY_EFFECT = "EXPERIMENTAL_FULL_CHAIN"
PAPER_CONFIG_VERSION = "paper_full_experimental_v1"
_OUTCOMES = ("Home", "Draw", "Away")


def _read(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text())


def _probability_delta(value: str | float | None = None) -> float:
    raw = value if value is not None else os.getenv("LLM_PAPER_MAX_PROBABILITY_DELTA", "0.01")
    try:
        delta = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("INVALID_LLM_PAPER_MAX_PROBABILITY_DELTA") from exc
    if not 0.0 < delta <= 0.03:
        raise ValueError("INVALID_LLM_PAPER_MAX_PROBABILITY_DELTA")
    return delta


def _identity(spec: Mapping[str, Any]) -> dict[str, Any]:
    policy = "|".join((
        str(spec["policy_version"]),
        f"claim_registry={spec['claim_registry_version']}",
        f"evidence_contract={spec['evidence_contract_version']}",
    ))
    return canonical_treatment(
        provider=str(spec["provider"]), model=str(spec["model"]),
        model_fingerprint=str(spec.get("model_fingerprint") or "unknown"),
        prompt_version=str(spec["prompt_version"]), schema_version=str(spec["schema_version"]),
        policy_version=policy, evidence_mode=str(spec["evidence_mode"]), odds_mode=str(spec["odds_mode"]),
        thinking_mode=spec["thinking_mode"], feature_snapshot_version=str(spec["feature_snapshot_version"]),
        market_policy_version=str(spec["market_policy_version"]), created_at=spec.get("created_at"),
    )


def load_paper_config(*, path: str | Path | None = None) -> dict[str, Any]:
    path = path or os.getenv("LLM_PAPER_TREATMENT_CONFIG", "config/deepseek_paper_full_experimental.json")
    config = _read(path)
    if config.get("config_version") != PAPER_CONFIG_VERSION:
        raise ValueError("INVALID_PAPER_EXPERIMENT_CONFIG_VERSION")
    spec = dict(config.get("treatment") or {})
    required = {"provider", "model", "prompt_version", "schema_version", "policy_version", "claim_registry_version",
                "evidence_contract_version", "feature_snapshot_version", "market_policy_version", "evidence_mode",
                "odds_mode", "thinking_mode", "created_at"}
    missing = sorted(field for field in required if spec.get(field) in (None, ""))
    if missing:
        raise ValueError("INCOMPLETE_PAPER_TREATMENT:" + ",".join(missing))
    identity = _identity(spec)
    if spec.get("treatment_id") and spec["treatment_id"] != identity["treatment_id"]:
        raise ValueError("PAPER_TREATMENT_ID_MISMATCH")
    config["treatment"] = {**spec, "treatment_id": identity["treatment_id"], "identity": identity}
    config["max_probability_delta"] = _probability_delta(config.get("max_probability_delta"))
    return config


def paper_assignment(*, config: Mapping[str, Any] | None = None, kill_switch_active: bool = False) -> dict[str, Any]:
    """Admission control.  This arm is never enabled outside PAPER_TRADING."""
    config = dict(config or load_paper_config())
    requested = os.getenv("LLM_INFLUENCE_MODE", "off").strip().lower() == PAPER_MODE
    compliance = startup_validation()
    allowed = bool(requested and compliance.get("paper_trading") and not compliance.get("real_money_execution")
                   and compliance.get("execution_capability_status") == "DISABLED"
                   and not compliance.get("statuses") and not kill_switch_active)
    if not requested:
        reason = "PAPER_EXPERIMENT_DISABLED"
    elif compliance.get("deployment_scope") != "PAPER_TRADING":
        reason = "PAPER_TRADING_SCOPE_REQUIRED"
    elif compliance.get("execution_capability_status") != "DISABLED" or compliance.get("real_money_execution"):
        reason = "EXECUTION_BOUNDARY_VIOLATION"
    elif compliance.get("statuses"):
        reason = str(compliance["statuses"][0])
    elif kill_switch_active:
        reason = "KILL_SWITCH_ACTIVE"
    else:
        reason = None
    return {"assigned": allowed, "reason": reason, "treatment": config["treatment"]["identity"],
            "max_probability_delta": config["max_probability_delta"], "policy_effect": PAPER_POLICY_EFFECT if allowed else "NONE",
            "rollout": "paper_trading", "compliance": compliance, "mode": PAPER_MODE}


def _normalise(values: Mapping[str, Any]) -> dict[str, float]:
    return normalise_probabilities(values)


def bounded_probability_adjustment(base: Mapping[str, Any], *, selected_outcome: str,
                                   signal: str, max_delta: float) -> dict[str, Any]:
    """Compatibility wrapper over the one canonical bounded implementation."""
    return _canonical_bounded_probability_adjustment(
        base, selected_outcome=selected_outcome, signal=signal, max_delta=max_delta,
    )


def reweight_margin_distribution(distribution: Mapping[Any, Any], target: Mapping[str, float]) -> dict[Any, float]:
    return _canonical_reweight_margin_distribution(distribution, target)


def _as_hda(raw: Mapping[str, Any]) -> dict[str, float]:
    return _normalise({"Home": raw.get("home", raw.get("Home")), "Draw": raw.get("draw", raw.get("Draw")),
                       "Away": raw.get("away", raw.get("Away"))})


def _flat_unit_stake(best: Mapping[str, Any] | None) -> float:
    """Existing evaluators use one unit; no dynamic staking policy exists here."""
    return 1.0 if best else 0.0


def run_paper_experiment(*, assignment: Mapping[str, Any], observed_identity: Mapping[str, Any],
                         context_assessment: Mapping[str, Any], poisson_data: Mapping[str, Any],
                         selection_kwargs: Mapping[str, Any], control_result: Mapping[str, Any],
                         market_odds: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return side-by-side hypothetical outputs; never mutates ``control_result``."""
    if not assignment.get("assigned"):
        return {"status": "PAPER_TREATMENT_UNAVAILABLE", "reason": assignment.get("reason"), "policy_effect": "NONE"}
    expected = assignment.get("treatment") or {}
    try:
        influence = run_bounded_influence(
            expected_identity=expected, observed_identity=observed_identity,
            context_assessment=context_assessment, poisson_data=poisson_data,
            selection_kwargs=selection_kwargs, control_result=control_result,
            market_odds=market_odds,
            max_probability_delta=float(assignment["max_probability_delta"]),
        )
    except Exception as exc:
        return {"status": "PAPER_TREATMENT_UNAVAILABLE", "reason": "PYTHON_RECOMPUTE_FAILED", "detail": str(exc)[:180], "policy_effect": "NONE"}
    return {
        "status": "PAPER_EXPERIMENTAL_AVAILABLE", "policy_effect": PAPER_POLICY_EFFECT,
        "paper_trading": True, "presentation_label": "EXPERIMENTAL / PAPER TRADING",
        "real_money_execution": False, "treatment_id": expected.get("treatment_id"),
        "source_evidence_treatment_id": observed_identity.get("treatment_id"),
        "evidence_snapshot_id": influence.get("evidence_snapshot_id"),
        "state_adjustment_scope": influence["state_adjustment_scope"],
        **{key: influence[key] for key in (
            "python_base_probabilities", "llm_adjusted_probabilities", "probability_delta",
            "adjustment_reason", "llm_signal", "applied_delta", "max_probability_delta",
            "bounded_adjustment_policy_version",
        )},
        "python_base": {"probabilities": influence["control"]["probabilities"],
                        "economics": influence["control"]["economics"],
                        "best_bet": influence["control"]["best_bet"],
                        "stake": _flat_unit_stake(influence["control"]["best_bet"]),
                        "stake_policy": "flat_unit_hypothetical_v1"},
        "llm_adjusted": {"probabilities": influence["treatment"]["probabilities"],
                         "economics": influence["treatment"]["economics"],
                         "best_bet": influence["treatment"]["best_bet"],
                         "stake": _flat_unit_stake(influence["treatment"]["best_bet"]),
                         "stake_policy": "flat_unit_hypothetical_v1"},
    }


def paper_snapshot_id(*, match_id: int | str, treatment_id: str, evidence_snapshot_id: str | None) -> str:
    raw = json.dumps({"match_id": match_id, "treatment_id": treatment_id, "evidence_snapshot_id": evidence_snapshot_id}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()
