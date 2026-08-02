"""Freeze paired, LLM-free source-arbitration evaluation snapshots."""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any, Mapping

from backend.core.eval.source_arbitration_eval import (
    ARBITRATION_MODES,
    DEFAULT_VALIDITY_LABEL,
    EvaluationModePayload,
    persist_paired_snapshots,
)
from backend.core.math.ensemble import _compute_ensemble_markets
from backend.core.prediction.lambda_computer import compute_legacy_lambda
from backend.core.prediction.source_arbitration import POLICY_VERSION
from backend.services.source_arbitration_service import (
    MatchArbitrationContext,
    _GOVERNED_LEGACY_KEYS,
)


EVALUATION_ENGINE_VERSION = (
    "source_only_pure_core_v2_no_legacy_league_reference"
)


def _raw_lambda(stats: Mapping[str, Any], side: str) -> float:
    keys = (
        ("xg_home_last5", "xg_home_pm", "xg_last5", "xg_per_match")
        if side == "home"
        else ("xg_away_last5", "xg_away_pm", "xg_last5", "xg_per_match")
    )
    for key in keys:
        value = stats.get(key)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return 1.3


def _downstream_modifier(
    final_stats: Mapping[str, Any],
    calculated_base: float | None,
    *,
    side: str,
) -> float:
    denominator = (
        calculated_base
        if calculated_base is not None
        else _raw_lambda(final_stats, side)
    )
    carrier = final_stats.get("adj_lambda")
    try:
        modifier = float(carrier) / float(denominator) if carrier is not None else 1.0
    except (TypeError, ValueError, ZeroDivisionError):
        return 1.0
    return max(0.5, min(1.5, modifier))


def _merge_final_context(
    final_stats: Mapping[str, Any],
    candidate_stats: Mapping[str, Any],
) -> dict[str, Any]:
    result = dict(candidate_stats)
    excluded = set(_GOVERNED_LEGACY_KEYS) | {
        "adj_lambda",
        "matches_played",
        "stats_source",
        "provider_confidence",
        "field_completeness",
        "sc_features",
        "_source_arbitration",
    }
    for key, value in final_stats.items():
        if key in excluded or str(key).startswith(("sc_", "ws_")):
            continue
        result[key] = value
    result["_source_arbitration"] = candidate_stats.get("_source_arbitration")
    return result


def _mode_output(
    *,
    match: Any,
    final_home_stats: Mapping[str, Any],
    final_away_stats: Mapping[str, Any],
    candidate_home_stats: Mapping[str, Any],
    candidate_away_stats: Mapping[str, Any],
    model_scope: str,
) -> tuple[dict[str, Any], float, float, dict[str, Any]]:
    home = _merge_final_context(final_home_stats, candidate_home_stats)
    away = _merge_final_context(final_away_stats, candidate_away_stats)
    # ``adj_lambda`` historically embeds a league average read from the mutable
    # legacy TeamStats table.  Without a same-provider PIT reference that would
    # contaminate every source-only arm, so v2 intentionally recomputes from the
    # frozen provider inputs and leaves the adjustment disabled.
    home.pop("adj_lambda", None)
    away.pop("adj_lambda", None)

    lambda_home, lambda_away, lambda_meta = compute_legacy_lambda(
        home,
        away,
        match.league,
        include_trace=True,
    )
    samples = [
        int(value)
        for value in (home.get("matches_played"), away.get("matches_played"))
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]
    probabilities = _compute_ensemble_markets(
        lambda_home,
        lambda_away,
        (
            home.get("var_goals_home")
            if home.get("var_goals_home") is not None
            else home.get("var_goals_overall")
        ),
        (
            away.get("var_goals_away")
            if away.get("var_goals_away") is not None
            else away.get("var_goals_overall")
        ),
        is_cup=model_scope != "club",
        n_matches=min(samples) if samples else None,
        is_nt=model_scope == "national_team",
        match_league=match.league,
    )
    return (
        {"home": home, "away": away},
        lambda_home,
        lambda_away,
        {
            "probabilities": probabilities,
            "lambda_meta": lambda_meta,
            "downstream_modifier": {
                "home": 1.0,
                "away": 1.0,
            },
            "evaluation_engine": EVALUATION_ENGINE_VERSION,
            "league_reference_adjustment": (
                "disabled_pending_same_provider_pit_reference"
            ),
        },
    )


def _actual_probabilities(result: Mapping[str, Any]) -> Mapping[str, Any]:
    probabilities = result.get("poisson_probs")
    return probabilities if isinstance(probabilities, Mapping) else {}


def _actual_lambdas(result: Mapping[str, Any]) -> tuple[float | None, float | None]:
    probabilities = _actual_probabilities(result)
    try:
        home = float(probabilities["lambda_home"])
        away = float(probabilities["lambda_away"])
    except (KeyError, TypeError, ValueError):
        return None, None
    return home, away


def _group_id(context: MatchArbitrationContext, match_id: int) -> str:
    raw = (
        f"{POLICY_VERSION}:{match_id}:"
        f"kickoff:{context.kickoff_at.isoformat()}:"
        f"decision:{context.decision_at.isoformat()}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def freeze_source_arbitration_evaluation(
    db: Any,
    *,
    prediction_service: Any,
    context: MatchArbitrationContext | None,
    match: Any,
    final_home_stats: Mapping[str, Any],
    final_away_stats: Mapping[str, Any],
    result: Mapping[str, Any],
    persist: bool,
    backtest: bool,
) -> dict[str, Any]:
    """Persist one complete five-mode forward snapshot group.

    No prediction or market-selection state is written here. Missing provider
    modes are represented by explicitly excluded rows so the operational
    fallback rate remains measurable.
    """
    if not persist or backtest:
        return {"status": "SKIPPED_NO_PERSIST"}
    if context is None or context.configured_mode == "legacy":
        return {"status": "SKIPPED_LEGACY_MODE"}
    if context.resolution is None:
        return {"status": "SKIPPED_NO_RESOLUTION"}

    match_id = int(getattr(match, "id"))
    kickoff_at = context.kickoff_at
    actual_mode = (
        "resolved_hybrid" if context.production_selected else "legacy_current"
    )
    evaluation_completed_at = datetime.utcnow()
    runtime_forward_valid = (
        context.decision_at < kickoff_at
        and evaluation_completed_at < kickoff_at
    )

    payloads: dict[str, EvaluationModePayload] = {}
    mode_outputs: dict[str, dict[str, Any]] = {}
    for mode, candidate_pair in context.candidate_mode_stats.items():
        try:
            canonical_input, lambda_home, lambda_away, output = _mode_output(
                match=match,
                final_home_stats=final_home_stats,
                final_away_stats=final_away_stats,
                candidate_home_stats=candidate_pair[0],
                candidate_away_stats=candidate_pair[1],
                model_scope=context.model_scope,
            )
            mode_outputs[mode] = {
                "canonical_input": canonical_input,
                "lambda_home": lambda_home,
                "lambda_away": lambda_away,
                **output,
            }
        except Exception as exc:
            mode_outputs[mode] = {"error": str(exc)[:500]}

    legacy_pair = (
        context.legacy_home_stats or {},
        context.legacy_away_stats or {},
    )
    if all(legacy_pair):
        try:
            canonical_input, lambda_home, lambda_away, output = _mode_output(
                match=match,
                final_home_stats=final_home_stats,
                final_away_stats=final_away_stats,
                candidate_home_stats=legacy_pair[0],
                candidate_away_stats=legacy_pair[1],
                model_scope=context.model_scope,
            )
            mode_outputs["legacy_current"] = {
                "canonical_input": canonical_input,
                "lambda_home": lambda_home,
                "lambda_away": lambda_away,
                **output,
            }
        except Exception as exc:
            mode_outputs["legacy_current"] = {"error": str(exc)[:500]}

    for mode in ARBITRATION_MODES:
        provenance = dict(context.candidate_mode_provenance.get(mode) or {})
        provenance.update(
            {
                "mode": mode,
                "competition": match.league,
                "source_influenced": mode != "legacy_current",
                "diagnostic_only": mode == "naive_both",
                "uses_llm": False,
                "used_for_final_prediction": mode == actual_mode,
                "evaluation_engine": EVALUATION_ENGINE_VERSION,
                "league_reference_adjustment": (
                    "disabled_pending_same_provider_pit_reference"
                ),
                "runtime_forward_valid": runtime_forward_valid,
                "family_sources": (
                    (provenance.get("resolution") or {}).get("family_sources")
                    or {}
                ),
                "selection_reasons": (
                    (provenance.get("resolution") or {}).get("selection_reasons")
                    or {}
                ),
            }
        )
        mode_output = mode_outputs.get(mode)
        if mode_output and "error" not in mode_output:
            canonical_input = {
                "match_id": match_id,
                "competition": match.league,
                "tier": context.tier,
                **mode_output["canonical_input"],
                "source_influenced": mode != "legacy_current",
            }
            probabilities = mode_output["probabilities"]
            lambda_home = mode_output["lambda_home"]
            lambda_away = mode_output["lambda_away"]
            provenance["lambda_meta"] = mode_output["lambda_meta"]
            provenance["downstream_modifier"] = mode_output[
                "downstream_modifier"
            ]
            provenance["evaluation_engine"] = mode_output.get(
                "evaluation_engine",
                EVALUATION_ENGINE_VERSION,
            )
        else:
            canonical_input = {
                "match_id": match_id,
                "competition": match.league,
                "tier": context.tier,
                "source_influenced": mode != "legacy_current",
            }
            probabilities = {}
            lambda_home = None
            lambda_away = None

        exclusion_reason = None
        if not runtime_forward_valid:
            exclusion_reason = "NOT_STRICTLY_PRE_KICKOFF"
        elif not probabilities:
            exclusion_reason = (
                "MODE_COMPUTATION_ERROR"
                if mode_output and mode_output.get("error")
                else "MODE_SOURCE_UNAVAILABLE"
            )
        violations = []
        resolution_payload = provenance.get("resolution")
        if isinstance(resolution_payload, Mapping):
            violations.extend(resolution_payload.get("violations") or [])
        if mode_output and mode_output.get("error"):
            violations.append(f"MODE_COMPUTATION_ERROR:{mode_output['error']}")

        payloads[mode] = EvaluationModePayload(
            canonical_input=canonical_input,
            source_provenance=provenance,
            probabilities=probabilities,
            lambda_home=lambda_home,
            lambda_away=lambda_away,
            tier=context.tier,
            validity_label=(
                DEFAULT_VALIDITY_LABEL
                if exclusion_reason is None
                else "EXCLUDED_SOURCE_ARBITRATION"
            ),
            excluded_from_metrics=exclusion_reason is not None,
            exclusion_reason=exclusion_reason,
            invariant_violations=tuple(violations),
        )

    group_id = _group_id(context, match_id)
    rows = persist_paired_snapshots(
        db,
        evaluation_group_id=group_id,
        match_id=match_id,
        policy_version=POLICY_VERSION,
        snapshot_at=context.decision_at,
        kickoff_at=kickoff_at,
        mode_payloads=payloads,
    )
    db.commit()
    return {
        "status": "FROZEN",
        "evaluation_group_id": group_id,
        "rows": len(rows),
        "actual_mode": actual_mode,
        "family_sources": dict(context.resolution.family_sources),
        "excluded_modes": [
            mode
            for mode, payload in payloads.items()
            if payload.excluded_from_metrics
        ],
    }


__all__ = [
    "EVALUATION_ENGINE_VERSION",
    "freeze_source_arbitration_evaluation",
]
