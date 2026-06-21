"""
Production vs Shadow Decision-Path Audit — Phase 14.

Static + light-runtime audit of WHERE the LLM sits in the production prediction
path versus the LLM-free shadow path. Surfaces production-readiness blockers so
the biggest one (LLM as decision maker) is explicit before replacement.

Audit-only. Does NOT remove the LLM, does NOT change production, no DB writes,
no Prediction rows, no Match.best_bet. 1xBet only.
"""
from __future__ import annotations

import argparse
import inspect
import json
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_BOOKMAKER = "1xBet"

_READINESS_BLOCKERS = [
    "LLM_USED_IN_PRODUCTION_DECISION_PATH",
    "NO_FORWARD_SAMPLE_YET",
    "CALIBRATION_NOT_VALIDATED",
    "PIT_SAFE_FEATURES_NOT_PROVEN",
]


def _production_path() -> dict:
    """Inspect production market-pick path (market_service + prediction_service)."""
    import backend.services.market_service as _ms
    import backend.services.prediction_service as _ps
    ms_src = inspect.getsource(_ms)
    ps_src = inspect.getsource(_ps)

    # Framework B: LLM Turn 1 is primary 1x2 direction source in market_service.
    uses_llm_direction = ("_llm_valid" in ms_src) or ("llm_pick" in ms_src.lower())
    # prediction_service runs the LLM ReAct turn for analysis/explanation.
    uses_llm_explanation = ("llm" in ps_src.lower()) or ("react" in ps_src.lower())
    # Python-side line + confidence selection.
    uses_python_selection = "_python_select_markets" in ms_src
    # prediction_service persists Prediction rows when persist=True.
    writes_predictions = ("Prediction(" in ps_src) or ("add(" in ps_src and "Prediction" in ps_src)

    return {
        "uses_llm_for_market_direction": bool(uses_llm_direction),
        "uses_llm_for_explanation": bool(uses_llm_explanation),
        "uses_python_market_selection": bool(uses_python_selection),
        "writes_prediction_rows": bool(writes_predictions),
    }


def _shadow_path() -> dict:
    """Inspect the LLM-free shadow path (shadow selector v2)."""
    import backend.core.prediction.shadow_market_selector_v2 as _sel
    sel_src = inspect.getsource(_sel)
    _llm_tokens = ("openai", "ollama_", "llm_service", "chat_completion", "chat_stream")
    uses_llm = any(t in sel_src.lower() for t in _llm_tokens)
    return {
        "uses_llm_for_market_direction": bool(uses_llm),
        "uses_llm_for_explanation": bool(uses_llm),
        "uses_shadow_selector_v2": True,
        "writes_prediction_rows": False,  # shadow tools never write Prediction
    }


def run(match_ids: list[int] | None = None, output_json: str | None = None) -> dict:
    """Audit production vs shadow decision path. No DB writes."""
    prod = _production_path()
    shadow = _shadow_path()

    blockers = list(_READINESS_BLOCKERS)
    if not prod["uses_llm_for_market_direction"]:
        # If the production path no longer uses the LLM for direction, drop that blocker.
        blockers = [b for b in blockers if b != "LLM_USED_IN_PRODUCTION_DECISION_PATH"]

    out = {
        "tool": "audit_prediction_decision_path",
        "bookmaker": _BOOKMAKER,
        "match_ids": match_ids or [],
        "production_path": prod,
        "shadow_path": shadow,
        "production_readiness_blockers": blockers,
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[decision-path-audit] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*70}")
    print("Production vs Shadow Decision-Path Audit — Phase 14")
    print(f"{'='*70}")
    print("  production_path:")
    for k, v in out["production_path"].items():
        print(f"    {k}: {v}")
    print("  shadow_path:")
    for k, v in out["shadow_path"].items():
        print(f"    {k}: {v}")
    print("  production_readiness_blockers:")
    for b in out["production_readiness_blockers"]:
        print(f"    - {b}")
    print('='*70 + "\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Production vs Shadow Decision-Path Audit (Phase 14)")
    ap.add_argument("--match-ids", default="", help="Comma-separated match IDs (optional)")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    ids = [int(x.strip()) for x in args.match_ids.split(",") if x.strip()]
    out = run(match_ids=ids, output_json=args.output_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
