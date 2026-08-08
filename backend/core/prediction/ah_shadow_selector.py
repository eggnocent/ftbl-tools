"""Shadow wrapper for the AH margin-surface selector."""

from __future__ import annotations

from typing import Any

from backend.core.prediction.ah_margin_surface import (
    select_price_aware_ah,
    select_target_matched_exact_ah,
)


def select_shadow_ah(
    shadow_probabilities: dict[str, Any],
    odds_summary: dict[str, Any] | None,
    *,
    calibration_context: dict[str, Any] | None = None,
    selector_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run AH shadow selection from the full margin distribution."""
    calibration = calibration_context or {}
    config = selector_config or {}
    result = select_price_aware_ah(
        shadow_probabilities.get("margin_distribution") or {},
        odds_summary,
        min_edge=float(config.get("min_edge", 0.05)),
        min_expected_profit=float(config.get("min_expected_profit", 0.0)),
        uncertainty_haircut=float(calibration.get("uncertainty_haircut", 0.0)),
    )
    result["metadata"].update(
        {
            "probability_engine": shadow_probabilities.get("engine", "unknown"),
            "margin_surface": (shadow_probabilities.get("metadata") or {}).get(
                "margin_surface", "unknown"
            ),
            "calibration_applied": bool(calibration.get("calibration_applied", False)),
            "calibration_version": calibration.get("calibration_version"),
            "uncertainty_haircut": float(calibration.get("uncertainty_haircut", 0.0)),
        }
    )
    result["warnings"] = list(result.get("warnings", []))
    if not result["metadata"]["calibration_applied"]:
        result["warnings"].append("CALIBRATION_NOT_APPLIED_SHADOW_ONLY")
    return result


def select_target_matched_shadow_ah(
    shadow_probabilities: dict[str, Any],
    odds_summary: dict[str, Any] | None,
    *,
    target: dict[str, Any],
) -> dict[str, Any]:
    """Run the first-cutover exact-line shadow against a production target."""
    result = select_target_matched_exact_ah(
        shadow_probabilities.get("margin_distribution") or {},
        odds_summary,
        side=str((target or {}).get("side") or ""),
        target_line=(target or {}).get("line"),
    )
    result["metadata"].update({
        "probability_engine": shadow_probabilities.get("engine", "unknown"),
        "margin_surface": (shadow_probabilities.get("metadata") or {}).get(
            "margin_surface", result["metadata"].get("margin_surface", "unknown")
        ),
    })
    return result
