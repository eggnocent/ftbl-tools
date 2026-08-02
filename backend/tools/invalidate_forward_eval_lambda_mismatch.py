"""Audit and invalidate incoherent legacy forward-eval snapshot pairs.

The historical defect stored pre-ensemble ``adj_lambda`` on a production row
while retaining probabilities calculated after later lambda adjustments (such
as DC ratings).  Such a row cannot be used in a paired source evaluation.

Default mode is read-only.  ``--apply`` only changes ``validity_label`` and
adds invalidation provenance to ``guard_debug``; it never deletes evidence or
reconstructs a lambda from probabilities.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from backend.core.math.ensemble import _compute_ensemble_markets
from backend.models.database import ForwardEvalSnapshot, SessionLocal


INVALID_LABEL = "FORWARD_INVALID_LAMBDA_PROB_MISMATCH"
_TOLERANCE = 0.005


def _expected_probabilities(snapshot: ForwardEvalSnapshot) -> dict[str, float] | None:
    if snapshot.lambda_home is None or snapshot.lambda_away is None:
        return None
    ensemble = _compute_ensemble_markets(snapshot.lambda_home, snapshot.lambda_away)
    p1x2 = ensemble.get("p1x2") or {}
    if any(p1x2.get(side) is None for side in ("home", "draw", "away")):
        return None
    return {side: float(p1x2[side]) / 100.0 for side in ("home", "draw", "away")}


def probability_lambda_mismatch(
    snapshot: ForwardEvalSnapshot,
    tolerance: float = _TOLERANCE,
) -> dict[str, Any] | None:
    """Return mismatch diagnostics, or ``None`` when the row is coherent."""
    expected = _expected_probabilities(snapshot)
    stored = {
        "home": snapshot.prob_home,
        "draw": snapshot.prob_draw,
        "away": snapshot.prob_away,
    }
    if expected is None or any(value is None for value in stored.values()):
        return None
    deltas = {side: abs(float(stored[side]) - expected[side]) for side in stored}
    max_delta = max(deltas.values())
    if max_delta <= tolerance:
        return None
    return {
        "max_delta": round(max_delta, 6),
        "deltas": {side: round(value, 6) for side, value in deltas.items()},
        "stored": {side: round(float(value), 6) for side, value in stored.items()},
        "expected_from_lambda": {side: round(value, 6) for side, value in expected.items()},
    }


def _debug_payload(snapshot: ForwardEvalSnapshot) -> dict[str, Any]:
    try:
        payload = json.loads(snapshot.guard_debug or "{}")
    except (TypeError, json.JSONDecodeError):
        payload = {}
    return payload if isinstance(payload, dict) else {}


def audit_or_invalidate(*, apply: bool = False, tolerance: float = _TOLERANCE) -> dict[str, Any]:
    """Find incoherent production rows and optionally exclude their exact pairs."""
    db = SessionLocal()
    try:
        production_rows = (
            db.query(ForwardEvalSnapshot)
            .filter(ForwardEvalSnapshot.snapshot_type == "production_current")
            .order_by(ForwardEvalSnapshot.id.asc())
            .all()
        )
        report: dict[str, Any] = {
            "scanned_production_rows": len(production_rows),
            "tolerance": tolerance,
            "mismatches": [],
            "invalidated_production_rows": 0,
            "invalidated_candidate_rows": 0,
            "unpaired_production_snapshot_ids": [],
        }
        now = datetime.now(timezone.utc).isoformat()

        for production in production_rows:
            mismatch = probability_lambda_mismatch(production, tolerance=tolerance)
            if mismatch is None:
                continue
            candidates = (
                db.query(ForwardEvalSnapshot)
                .filter(
                    ForwardEvalSnapshot.match_id == production.match_id,
                    ForwardEvalSnapshot.snapshot_type == "whoscored_candidate",
                    ForwardEvalSnapshot.computed_at == production.computed_at,
                )
                .all()
            )
            item = {
                "production_snapshot_id": production.id,
                "match_id": production.match_id,
                "computed_at": production.computed_at,
                "production_validity": production.validity_label,
                "candidate_snapshot_ids": [candidate.id for candidate in candidates],
                **mismatch,
            }
            report["mismatches"].append(item)
            if not candidates:
                report["unpaired_production_snapshot_ids"].append(production.id)

            if not apply:
                continue
            for snapshot in [production, *candidates]:
                if snapshot.validity_label == INVALID_LABEL:
                    continue
                debug = _debug_payload(snapshot)
                debug["invalidation"] = {
                    "reason": "LAMBDA_PROB_MISMATCH",
                    "invalidated_at": now,
                    "previous_validity_label": snapshot.validity_label,
                    "paired_production_snapshot_id": production.id,
                    "max_probability_delta": mismatch["max_delta"],
                }
                snapshot.validity_label = INVALID_LABEL
                snapshot.guard_debug = json.dumps(debug, ensure_ascii=False, default=str)
                if snapshot is production:
                    report["invalidated_production_rows"] += 1
                else:
                    report["invalidated_candidate_rows"] += 1

        if apply:
            db.commit()
        return report
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Persist invalid validity labels.")
    parser.add_argument(
        "--tolerance",
        type=float,
        default=_TOLERANCE,
        help=f"Maximum accepted absolute probability delta (default: {_TOLERANCE}).",
    )
    args = parser.parse_args()
    if args.tolerance < 0:
        parser.error("--tolerance must be non-negative")
    print(json.dumps(
        audit_or_invalidate(apply=args.apply, tolerance=args.tolerance),
        ensure_ascii=False,
        indent=2,
        default=str,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
