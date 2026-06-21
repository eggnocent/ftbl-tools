"""
Candidate Contract Drift Audit — Phase 24.

Checks that all tools in the shadow pipeline use the same configuration
as the frozen candidate contract. Any divergence is flagged as drift.
No DB writes. No LLM. Audit-only.
"""
from __future__ import annotations

import argparse
import inspect
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# Drift codes
_LAMBDA_MODE_DRIFT        = "LAMBDA_MODE_DRIFT"
_PROBABILITY_ENGINE_DRIFT = "PROBABILITY_ENGINE_DRIFT"
_BOOKMAKER_DRIFT          = "BOOKMAKER_DRIFT"
_LLM_USAGE_DRIFT          = "LLM_USAGE_DRIFT"
_CALIBRATION_DRIFT        = "CALIBRATION_DRIFT"
_PRODUCTION_FLAG_DRIFT    = "PRODUCTION_FLAG_DRIFT"
_MARKET_SELECTOR_DRIFT    = "MARKET_SELECTOR_DRIFT"
_DECISION_CONTRACT_DRIFT  = "DECISION_CONTRACT_DRIFT"


def _check_source(module_src: str, tool_name: str, contract: dict) -> list[dict]:
    """Inspect source of a tool module for contract drift."""
    drifts: list[dict] = []

    # lambda_source
    if "compute_production_compatible_lambda_pit" not in module_src:
        drifts.append({
            "tool": tool_name, "code": _LAMBDA_MODE_DRIFT,
            "expected": contract["lambda_source"],
            "observed": "compute_production_compatible_lambda_pit NOT FOUND IN SOURCE",
        })

    # bookmaker — tools that mention bookmaker must mention 1xBet
    if "bookmaker" in module_src.lower() or "1xbet" in module_src.lower():
        if "1xBet" not in module_src and "1xbet" not in module_src.lower():
            drifts.append({
                "tool": tool_name, "code": _BOOKMAKER_DRIFT,
                "expected": contract["bookmaker"],
                "observed": "NO_1XBET_REFERENCE_IN_SOURCE",
            })

    # LLM usage — production tools must not call chat_completion/chat_stream
    llm_calls = [x for x in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat")
                 if x in module_src]
    if llm_calls and contract.get("uses_llm") is False:
        drifts.append({
            "tool": tool_name, "code": _LLM_USAGE_DRIFT,
            "expected": "uses_llm=False",
            "observed": f"LLM_CALLS_FOUND:{llm_calls}",
        })

    # Calibration — must not fit calibration
    cal_calls = [x for x in ("calibration.fit", "fit_platt", "LogisticRegression",
                               "IsotonicRegression", "platt_coefficients")
                 if x in module_src]
    if cal_calls and contract.get("calibration") == "none":
        drifts.append({
            "tool": tool_name, "code": _CALIBRATION_DRIFT,
            "expected": "calibration=none",
            "observed": f"CALIBRATION_FIT_CALLS_FOUND:{cal_calls}",
        })

    # Production writes
    prod_writes = [x for x in ("db.add(", "db.commit(", ".best_bet =") if x in module_src]
    if prod_writes and not contract.get("production_allowed"):
        drifts.append({
            "tool": tool_name, "code": _PRODUCTION_FLAG_DRIFT,
            "expected": "production_allowed=False",
            "observed": f"PRODUCTION_WRITES_FOUND:{prod_writes}",
        })

    # Market selector — shadow tools must NOT call _python_select_markets
    if "_python_select_markets(" in module_src:
        drifts.append({
            "tool": tool_name, "code": _MARKET_SELECTOR_DRIFT,
            "expected": f"market_selector={contract.get('market_selector')}",
            "observed": "_python_select_markets_CALLED",
        })

    return drifts


def _get_tool_source(module_path: str) -> str | None:
    try:
        return Path(module_path).read_text()
    except Exception:
        return None


def run(candidate_contract: str = "shadow_v2_pit_candidate_v1",
        output_json: str | None = None) -> dict:

    from backend.core.prediction.shadow_candidate_contract import (
        get_candidate_contract, validate_shadow_candidate_contract)

    contract = get_candidate_contract(candidate_contract)
    validation = validate_shadow_candidate_contract(contract)

    all_drifts: list[dict] = []

    # Validate contract itself first
    if not validation["valid"]:
        all_drifts.append({
            "tool": "shadow_candidate_contract",
            "code": "CONTRACT_INVALID",
            "expected": "valid=True",
            "observed": f"ERRORS:{validation['errors']}",
        })

    # Tools to audit
    import backend.tools.replay_pit_safe_model_core as _replay_core
    import backend.tools.replay_pit_probability_engine_ablation as _engine_ablation
    import backend.tools.report_shadow_candidate_v1 as _candidate_report
    import backend.tools.report_model_production_readiness as _readiness

    _tools = [
        ("replay_pit_safe_model_core",             inspect.getsource(_replay_core)),
        ("replay_pit_probability_engine_ablation", inspect.getsource(_engine_ablation)),
        ("report_shadow_candidate_v1",             inspect.getsource(_candidate_report)),
        ("report_model_production_readiness",      inspect.getsource(_readiness)),
    ]

    for tool_name, src in _tools:
        if src:
            tool_drifts = _check_source(src, tool_name, contract)
            all_drifts.extend(tool_drifts)

    # Specific cross-checks between tools
    # replay_pit_safe_model_core: must reference shadow_candidate_contract if --candidate-contract used
    # (advisory only — actual wiring uses --candidate-contract flag at runtime)
    replay_src = inspect.getsource(_replay_core)
    if "candidate_contract" not in replay_src and "candidate-contract" not in replay_src:
        all_drifts.append({
            "tool": "replay_pit_safe_model_core",
            "code": _DECISION_CONTRACT_DRIFT,
            "expected": "candidate_contract_flag_present",
            "observed": "CANDIDATE_CONTRACT_WIRING_NOT_FOUND",
            "severity": "WARNING",
        })

    # report_shadow_candidate_v1: must import shadow_candidate_contract
    candidate_src = inspect.getsource(_candidate_report)
    if "shadow_candidate_contract" not in candidate_src:
        all_drifts.append({
            "tool": "report_shadow_candidate_v1",
            "code": _DECISION_CONTRACT_DRIFT,
            "expected": "imports_shadow_candidate_contract",
            "observed": "CONTRACT_IMPORT_NOT_FOUND",
        })

    # report_model_production_readiness: should mention shadow_candidate block
    readiness_src = inspect.getsource(_readiness)
    if "shadow_candidate" not in readiness_src:
        all_drifts.append({
            "tool": "report_model_production_readiness",
            "code": _DECISION_CONTRACT_DRIFT,
            "expected": "shadow_candidate_block_present",
            "observed": "SHADOW_CANDIDATE_BLOCK_NOT_FOUND",
            "severity": "WARNING",
        })

    # Separate errors vs warnings
    errors = [d for d in all_drifts if d.get("severity") != "WARNING"]
    warnings = [d for d in all_drifts if d.get("severity") == "WARNING"]

    out = {
        "tool": "audit_candidate_contract_drift",
        "candidate_id": candidate_contract,
        "contract_valid": validation["valid"],
        "drift_detected": len(errors) > 0,
        "warning_count": len(warnings),
        "drift_items": errors,
        "drift_warnings": warnings,
        "tools_audited": [t for t, _ in _tools],
        "contract_snapshot": {
            k: contract[k] for k in (
                "candidate_id", "lambda_source", "probability_engine",
                "market_selector", "bookmaker", "uses_llm",
                "calibration", "production_allowed", "decision_contract")
        },
        "used_for_final_prediction": False,
        "production_write": False,
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[drift-audit] Written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*72}")
    print(f"Candidate Contract Drift Audit — {out.get('candidate_id')}")
    print(f"{'='*72}")
    print(f"  contract_valid: {out['contract_valid']}")
    print(f"  drift_detected: {out['drift_detected']}  warnings: {out['warning_count']}")
    print(f"  tools_audited: {out['tools_audited']}")
    if out["drift_items"]:
        print("  DRIFT ITEMS:")
        for d in out["drift_items"]:
            print(f"    [{d['code']}] {d['tool']}: expected={d['expected']}, observed={d['observed']}")
    if out["drift_warnings"]:
        print("  WARNINGS:")
        for w in out["drift_warnings"]:
            print(f"    [{w['code']}] {w['tool']}: {w.get('observed')}")
    print('='*72 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Candidate Contract Drift Audit (Phase 24)")
    ap.add_argument("--candidate-contract", default="shadow_v2_pit_candidate_v1")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(candidate_contract=args.candidate_contract, output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
