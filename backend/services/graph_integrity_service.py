"""Reusable graph integrity audit service.

The CLI, prediction snapshot builder, and tests should call this module rather
than shelling out to the audit tool.
"""

from __future__ import annotations

import os
from typing import Any

from sqlalchemy.orm import Session

from backend.models.database import Match


class MatchGraphAuditNotFound(LookupError):
    """Raised when a graph audit is requested for an unknown match."""


def audit_match_graph(db: Session, match_id: int, strict: bool = True) -> dict[str, Any]:
    """Return a stable graph integrity audit payload for one match."""
    match = db.query(Match).filter(Match.id == int(match_id)).first()
    if not match:
        raise MatchGraphAuditNotFound(f"match {match_id} not found")

    from backend.tools.audit_match_graph_integrity import build_audit, build_strict_audit

    raw = build_strict_audit(db, match_id) if strict else build_audit(db, match_id)
    warnings = list(raw.get("warnings") or [])
    failures = list(raw.get("failures") or raw.get("all_failures") or [])

    player_governance = _player_feature_governance(db, match)
    warnings.extend(player_governance.get("warnings") or [])
    failures.extend(player_governance.get("failures") or [])

    warnings = _dedupe(warnings)
    failures = _dedupe(failures)
    result = "FAIL" if failures else ("WARN" if warnings else "PASS")

    details = {
        "team_identity": raw.get("team_identity"),
        "provider_match_ids": raw.get("provider_match_ids"),
        "history_context": raw.get("history_context"),
        "lineup": raw.get("lineup"),
        "player_stats": raw.get("player_stats"),
        "player_governance": player_governance.get("details") or {},
        "manager": raw.get("manager"),
        "fifa_ranking": raw.get("fifa_ranking"),
        "odds": raw.get("odds"),
        "data_summary": raw.get("data_summary"),
        "strict": raw.get("strict"),
        "strict_sections": raw.get("strict_sections"),
        "strict_failures": raw.get("strict_failures", []),
        "strict_warnings": raw.get("strict_warnings", []),
    }

    return {
        "match_id": str(match.id),
        "fixture": f"{match.home_team} vs {match.away_team}",
        "kickoff": str(match.match_date) if match.match_date else None,
        "result": result,
        "failures": failures,
        "warnings": warnings,
        "ready_for_ui": result in {"PASS", "WARN"},
        "ready_for_prematch_analysis": result in {"PASS", "WARN"},
        "ready_for_prediction_data_layer": result in {"PASS", "WARN"},
        "ready_for_prediction_production": False,
        "details": details,
        "_raw": raw,
    }


def audit_match_graph_integrity(db: Session, match_id: int, strict: bool = True) -> dict[str, Any]:
    """Backward-compatible alias for the old snapshot-builder import."""
    return audit_match_graph(db, match_id, strict=strict)


def _player_feature_governance(db: Session, match: Match) -> dict[str, Any]:
    warnings: list[str] = []
    failures: list[str] = []
    details: dict[str, Any] = {}
    try:
        from backend.core.prediction.snapshot_builder import _fotmob_player_join_section

        section = _fotmob_player_join_section(
            db,
            int(match.id),
            match_status=getattr(match, "status", None),
            kickoff_at=getattr(match, "match_date", None),
        )
        ui = section.get("player_stats_ui") or {}
        pred = section.get("player_stats_prediction") or {}
        details = {
            "player_stats_ui": ui,
            "player_stats_prediction": pred,
            "player_prediction_features_available": section.get("player_prediction_features_available"),
            "player_prediction_reason": section.get("player_prediction_reason"),
            "prediction_player_join_mode": section.get("prediction_player_join_mode"),
            "player_graph_feature_mode": section.get("player_graph_feature_mode"),
        }

        joined = int(pred.get("joined_season_stats") or 0)
        provider_exact_coverage = float(pred.get("provider_exact_coverage") or 0.0)
        threshold = float(os.environ.get("PLAYER_PROVIDER_EXACT_THRESHOLD", "0.80"))
        production_allowed = bool(pred.get("production_allowed"))
        shadow_allowed = bool(pred.get("shadow_allowed"))
        heuristic_joined = int(pred.get("joined_heuristic_approved") or 0)

        if joined and not production_allowed and provider_exact_coverage < threshold:
            warnings.append("PLAYER_PROVIDER_EXACT_COVERAGE_LOW")

        if heuristic_joined and shadow_allowed and not production_allowed:
            warnings.append("PLAYER_FEATURE_SHADOW_ONLY")

        leakage_reasons = ui.get("leakage_guard_reasons") or []
        blocked_by_leakage_guard = (
            pred.get("reason") == "player_profile_not_prematch_safe"
            and any(
                "post_kickoff" in str(reason)
                or "scraped_after_kickoff" in str(reason)
                or "event_fields_populated" in str(reason)
                for reason in leakage_reasons
            )
        )
        if ui.get("display_allowed") and not pred.get("prediction_allowed") and blocked_by_leakage_guard:
            warnings.append("PLAYER_POST_KICKOFF_BLOCKED")
    except Exception as exc:
        warnings.append("PLAYER_FEATURE_GOVERNANCE_AUDIT_UNAVAILABLE")
        details = {"error": str(exc)[:240]}

    return {"warnings": warnings, "failures": failures, "details": details}


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out
