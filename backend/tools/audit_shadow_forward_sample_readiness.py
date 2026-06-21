"""
Audit PIT-safe LLM-free forward sample readiness — Phase 18.

Counts only clean FORWARD shadow snapshots that are eligible for monitoring and
calibration. Retrospective/debug rows, LLM-used rows, non-PIT rows, and excluded
rows never count. Audit-only; no DB writes.
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

ROUGH_MONITORING_MIN = 20
CALIBRATION_MIN = 100
_CAPTURE_BLOCKERS = (
    "NO_1XBET_ODDS",
    "ODDS_NOT_PRE_KICKOFF",
    "ODDS_STALE",
    "NO_EDGE_UNDER_PIT_LAMBDA",
)


def _capture_blockers_from_freeze_json(freeze_json: str | None) -> dict[str, int]:
    blockers = {k: 0 for k in _CAPTURE_BLOCKERS}
    if not freeze_json:
        return blockers
    path = Path(freeze_json)
    if not path.exists():
        return blockers
    try:
        data = json.loads(path.read_text())
    except Exception:
        return blockers
    skipped = (data.get("summary") or {}).get("skipped_reasons") or {}
    for key in blockers:
        blockers[key] = int(skipped.get(key, 0) or 0)
    return blockers


def run(output_json: str | None = None, freeze_json: str | None = None) -> dict:
    from backend.models.database import GraphShadowWatchlistSnapshot, SessionLocal, init_db

    init_db()
    db = SessionLocal()
    try:
        rows = db.query(GraphShadowWatchlistSnapshot).all()
    finally:
        db.close()

    forward = [
        r for r in rows
        if r.snapshot_mode == "FORWARD" and not bool(r.excluded_from_metrics)
    ]
    pit_safe = [
        r for r in forward
        if bool(r.uses_llm) is False
        and bool(r.use_pit_lambda) is True
        and bool(r.forward_sample_eligible) is True
    ]
    retrospective_debug = [
        r for r in rows
        if r.snapshot_mode == "RETROSPECTIVE_DEBUG"
        or bool(r.is_retrospective_debug)
        or bool(r.excluded_from_metrics)
    ]

    current = len(pit_safe)
    eligible_for_monitoring = current >= ROUGH_MONITORING_MIN
    eligible_for_calibration = current >= CALIBRATION_MIN
    reason = None if eligible_for_calibration else "INSUFFICIENT_PIT_SAFE_FORWARD_SAMPLE"
    capture_blockers = _capture_blockers_from_freeze_json(freeze_json)

    out = {
        "tool": "audit_shadow_forward_sample_readiness",
        "forward_snapshots": len(forward),
        "pit_safe_llm_free_forward_snapshots": current,
        "retrospective_debug_snapshots": len(retrospective_debug),
        "eligible_for_monitoring": eligible_for_monitoring,
        "eligible_for_calibration": eligible_for_calibration,
        "minimum_required": {
            "rough_monitoring": ROUGH_MONITORING_MIN,
            "calibration": CALIBRATION_MIN,
        },
        "calibration_gate": {
            "eligible": eligible_for_calibration,
            "reason": reason,
            "current_forward_sample": current,
            "required_forward_sample": CALIBRATION_MIN,
        },
        "capture_blockers": capture_blockers,
        "next_action": "REFRESH_ODDS_OR_WAIT_FOR_MATCHES_IN_FREEZE_WINDOW",
        "used_for_final_prediction": False,
        "production_write": False,
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[forward-readiness] Report written to {output_json}")
    return out


def _print_report(out: dict) -> None:
    print(f"\n{'='*70}")
    print("Shadow Forward Sample Readiness — Phase 18")
    print(f"{'='*70}")
    print(f"  forward_snapshots={out['forward_snapshots']}")
    print("  pit_safe_llm_free_forward_snapshots="
          f"{out['pit_safe_llm_free_forward_snapshots']}")
    print(f"  eligible_for_monitoring={out['eligible_for_monitoring']}")
    print(f"  eligible_for_calibration={out['eligible_for_calibration']}")
    print(f"  calibration_reason={out['calibration_gate']['reason']}")
    print(f"  capture_blockers={out['capture_blockers']}")
    print(f"  next_action={out['next_action']}")
    print(f"{'='*70}\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Audit shadow forward sample readiness")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--freeze-json", default=None,
                    help="Optional freeze/dry-run JSON whose skipped_reasons feed capture_blockers")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(output_json=args.output_json, freeze_json=args.freeze_json)
    if not args.quiet:
        _print_report(out)


if __name__ == "__main__":
    main()
