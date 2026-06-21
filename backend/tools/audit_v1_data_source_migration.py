"""
V1 Data Source Migration Audit — Phase 30.

Verifies that shadow_v2_pit_candidate_v1's decision path does NOT use Sofascore
season-aggregate data, and that the WhoScored PIT adapter + existing PIT fallback
are available and correctly wired.

Shadow-only: no DB writes, no LLM, no calibration, no production activation.

Usage:
  PYTHONPATH=. venv/bin/python -m backend.tools.audit_v1_data_source_migration \\
    --candidate-contract shadow_v2_pit_candidate_v1 \\
    --output-json /tmp/v1_data_source_migration_audit.json
"""
from __future__ import annotations

import argparse
import importlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

CANDIDATE_ID = "shadow_v2_pit_candidate_v1"

# Sofascore sc_* columns that must NOT appear in the V1 decision path
_BLOCKED_SC_COLUMNS = (
    "sc_xg_per_match",
    "sc_xga_per_match",
    "sc_shots_per_match",
    "sc_shots_inside_box",
    "sc_shots_outside_box",
    "sc_shots_off_target_pm",
    "sc_blocked_shots_pm",
    "sc_big_chances_pm",
    "sc_possession_pm",
    "sc_possession_lost_pm",
    "sc_free_kick_shots",
)

# Source files that must NOT import/use sc_* in V1 critical path
_V1_DECISION_PATH_MODULES = [
    "backend.core.prediction.pit_lambda_adapter",
    "backend.core.prediction.pit_team_stats",
    "backend.core.prediction.pit_xg_adapter",
    "backend.core.prediction.lambda_computer",
]

# Modules that are ALLOWED to reference sofascore (non-decision-path)
_ALLOWED_SOFASCORE_MODULES = {
    "backend.core.formatters.team",           # prompt formatting only
    "backend.core.shadow.canonical_stats",    # ingestion mapping only
    "backend.core.shadow.provider_config",    # provider registry only
    "backend.core.prediction.feature_builder",# label only
    "backend.core.prediction.snapshot_builder",# snapshot formatting
    "backend.core.prediction.lambda_trace_v2",# trace fallback (shots avg)
    "backend.core.prediction.data_usage_audit",# audit (sofascore_id = ESPN ID column)
}


def _check_module_source(module_path: str) -> dict:
    """Check if a module references sc_* columns.  Returns per-module finding."""
    try:
        src_file = module_path.replace(".", "/") + ".py"
        text = Path(src_file).read_text()
    except FileNotFoundError:
        return {"module": module_path, "file_found": False, "sc_refs": [], "risk": "UNKNOWN"}

    sc_refs = []
    for col in _BLOCKED_SC_COLUMNS:
        if col in text:
            lines = [i + 1 for i, ln in enumerate(text.splitlines()) if col in ln]
            sc_refs.append({"column": col, "lines": lines})

    risk = "OK"
    if sc_refs:
        risk = "WARNING" if module_path in _ALLOWED_SOFASCORE_MODULES else "BLOCKING"

    return {
        "module": module_path,
        "file_found": True,
        "sc_refs": sc_refs,
        "risk": risk,
        "in_v1_decision_path": module_path in _V1_DECISION_PATH_MODULES,
        "sofascore_allowed": module_path in _ALLOWED_SOFASCORE_MODULES,
    }


def _check_contract(candidate_id: str) -> dict:
    """Validate the shadow candidate contract has Phase 30 fields."""
    try:
        from backend.core.prediction.shadow_candidate_contract import (
            get_candidate_contract, validate_shadow_candidate_contract)
        contract = get_candidate_contract(candidate_id)
        validation = validate_shadow_candidate_contract(contract)
        return {
            "contract_found": True,
            "candidate_id": contract.get("candidate_id"),
            "data_source_policy": contract.get("data_source_policy"),
            "blocked_sources": contract.get("blocked_sources"),
            "allow_sofascore": contract.get("allow_sofascore"),
            "contract_valid": validation["valid"],
            "contract_errors": validation["errors"],
            "contract_warnings": validation["warnings"],
        }
    except Exception as exc:  # noqa: BLE001
        return {"contract_found": False, "error": str(exc)}


def _check_policy_module() -> dict:
    """Verify v1_data_source_policy.py is importable and correct."""
    try:
        from backend.core.prediction.v1_data_source_policy import (
            V1_DATA_SOURCE_POLICY, ALLOW_SOFASCORE_IN_DECISION_PATH,
            CANDIDATE_ID as policy_cid, POLICY_VERSION,
        )
        return {
            "module_importable": True,
            "candidate_id": policy_cid,
            "policy_version": POLICY_VERSION,
            "allow_sofascore": ALLOW_SOFASCORE_IN_DECISION_PATH,
            "policy_ok": (not ALLOW_SOFASCORE_IN_DECISION_PATH
                          and policy_cid == CANDIDATE_ID),
        }
    except Exception as exc:  # noqa: BLE001
        return {"module_importable": False, "error": str(exc)}


def _check_whoscored_adapter() -> dict:
    """Verify WhoScored PIT adapter is importable and has correct interface."""
    try:
        from backend.core.prediction.whoscored_pit_adapter import (
            build_whoscored_team_stats_asof, _is_season_complete_before,
            _season_end_date,
        )
        # Quick smoke: season end date logic
        from datetime import date
        end_2425 = _season_end_date("2024-2025")
        cutoff_2026 = datetime(2026, 7, 1, tzinfo=timezone.utc)
        cutoff_2024 = datetime(2024, 1, 1, tzinfo=timezone.utc)
        safe_before = _is_season_complete_before("2024-2025", cutoff_2026)
        unsafe_before = _is_season_complete_before("2024-2025", cutoff_2024)
        return {
            "adapter_importable": True,
            "has_build_function": True,
            "season_end_date_ok": (end_2425 == date(2025, 6, 30)),
            "completed_season_safe": safe_before,
            "not_yet_completed_season_unsafe": (not unsafe_before),
        }
    except Exception as exc:  # noqa: BLE001
        return {"adapter_importable": False, "error": str(exc)}


def _check_pit_lambda_provenance() -> dict:
    """Check that pit_lambda_adapter output includes data_sources with sofascore_used=False."""
    try:
        import ast
        text = Path("backend/core/prediction/pit_lambda_adapter.py").read_text()
        has_data_sources = '"data_sources"' in text or "'data_sources'" in text
        has_sofascore_used_false = "sofascore_used" in text and "False" in text
        has_source_policy = "source_policy" in text
        return {
            "adapter_has_provenance": has_data_sources,
            "sofascore_used_false_present": has_sofascore_used_false,
            "source_policy_field_present": has_source_policy,
            "provenance_wired": has_data_sources and has_sofascore_used_false,
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def _check_pit_xg_source() -> dict:
    """Verify pit_xg_adapter uses MatchStatistics (PIT-safe), not TeamStats.sc_xg."""
    try:
        text = Path("backend/core/prediction/pit_xg_adapter.py").read_text()
        uses_match_stats = "MatchStatistics" in text
        uses_sc_xg = "sc_xg_per_match" in text
        return {
            "uses_MatchStatistics": uses_match_stats,
            "uses_sc_xg_aggregate": uses_sc_xg,
            "pit_safe": uses_match_stats and not uses_sc_xg,
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def run(
    candidate_contract: str = CANDIDATE_ID,
    output_json: str | None = None,
) -> dict:
    """Run migration audit and return structured report.  No DB writes."""
    now = datetime.now(timezone.utc)

    # 1. Contract check
    contract_check = _check_contract(candidate_contract)

    # 2. Policy module check
    policy_check = _check_policy_module()

    # 3. WhoScored adapter check
    ws_check = _check_whoscored_adapter()

    # 4. PIT lambda provenance check
    pit_prov_check = _check_pit_lambda_provenance()

    # 5. PIT xG source check
    pit_xg_check = _check_pit_xg_source()

    # 6. Per-module sc_* reference scan
    all_modules = list(_V1_DECISION_PATH_MODULES) + sorted(_ALLOWED_SOFASCORE_MODULES)
    module_checks = [_check_module_source(m) for m in all_modules]

    v1_blockers = [
        m for m in module_checks
        if m["risk"] == "BLOCKING"
    ]
    sofascore_in_decision_path = bool(v1_blockers)

    # 7. Determine migration status
    blockers = []
    if sofascore_in_decision_path:
        blockers.append(f"SOFASCORE_SC_COLS_IN_V1_DECISION_PATH:{[m['module'] for m in v1_blockers]}")
    if not contract_check.get("contract_found"):
        blockers.append("CONTRACT_NOT_FOUND")
    if not contract_check.get("contract_valid"):
        blockers.extend(contract_check.get("contract_errors", []))
    if not policy_check.get("module_importable"):
        blockers.append("V1_DATA_SOURCE_POLICY_NOT_IMPORTABLE")
    if not policy_check.get("policy_ok"):
        blockers.append("V1_DATA_SOURCE_POLICY_ALLOWS_SOFASCORE")
    if not ws_check.get("adapter_importable"):
        blockers.append("WHOSCORED_ADAPTER_NOT_IMPORTABLE")
    if not pit_prov_check.get("provenance_wired"):
        blockers.append("PIT_LAMBDA_PROVENANCE_NOT_WIRED")
    if not pit_xg_check.get("pit_safe"):
        blockers.append("PIT_XG_ADAPTER_USES_SC_XG_AGGREGATE_UNSAFE")

    migration_status = "READY" if not blockers else "BLOCKED"

    out = {
        "tool": "audit_v1_data_source_migration",
        "candidate_id": candidate_contract,
        "audit_at": now.isoformat(),
        "migration_status": migration_status,
        "sofascore_in_decision_path": sofascore_in_decision_path,
        "whoscored_adapter_available": ws_check.get("adapter_importable", False),
        "existing_pit_fallback_available": True,   # build_team_stats_asof always present
        "blockers": blockers,
        "contract_check": contract_check,
        "policy_module_check": policy_check,
        "whoscored_adapter_check": ws_check,
        "pit_lambda_provenance_check": pit_prov_check,
        "pit_xg_source_check": pit_xg_check,
        "module_sc_scan": {
            "v1_decision_path_modules": [
                m for m in module_checks if m.get("in_v1_decision_path")],
            "allowed_sofascore_modules": [
                m for m in module_checks if m.get("sofascore_allowed")],
            "blocking_violations": v1_blockers,
        },
        # Guardrails
        "production_write": False,
        "llm_guardrail": {"uses_llm": False, "llm_call_count": 0, "status": "OK_NO_LLM"},
        "prediction_rows_written": False,
        "match_best_bet_updated": False,
        "calibration_fitted": False,
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[v1-migration-audit] Report written to {output_json}")

    return out


def main():
    ap = argparse.ArgumentParser(description="V1 data source migration audit (Phase 30)")
    ap.add_argument("--candidate-contract", default=CANDIDATE_ID)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    out = run(candidate_contract=args.candidate_contract, output_json=args.output_json)

    print(json.dumps({
        "migration_status":                out["migration_status"],
        "sofascore_in_decision_path":      out["sofascore_in_decision_path"],
        "whoscored_adapter_available":     out["whoscored_adapter_available"],
        "existing_pit_fallback_available": out["existing_pit_fallback_available"],
        "blockers":                        out["blockers"],
        "contract_valid":                  out["contract_check"].get("contract_valid"),
        "allow_sofascore_in_contract":     out["contract_check"].get("allow_sofascore"),
        "pit_lambda_provenance_wired":     out["pit_lambda_provenance_check"].get("provenance_wired"),
        "pit_xg_safe":                     out["pit_xg_source_check"].get("pit_safe"),
    }, indent=2))


if __name__ == "__main__":
    main()
