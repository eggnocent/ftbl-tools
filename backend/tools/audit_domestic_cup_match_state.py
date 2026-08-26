"""Read-only coverage and safety audit for domestic-cup match state."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json

from backend.core.domestic_competitions import DOMESTIC_CUP_NAMES
from backend.models.database import (
    DomesticCupMatchStateObservation,
    DomesticCupMatchStateShadowResult,
    DomesticCupMatchStateShadowSnapshot,
    Match,
    MatchCompetitionContext,
    SessionLocal,
)
from backend.services.domestic_cup_match_state import (
    resolve_domestic_cup_match_state,
)


def audit_match_states(db, *, as_of: datetime | None = None) -> dict:
    cutoff = as_of or datetime.utcnow()
    matches = db.query(Match).filter(
        Match.league.in_(tuple(DOMESTIC_CUP_NAMES)),
    ).order_by(Match.id).all()
    state_counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    competition_counts: Counter[str] = Counter()
    aggregate_unavailable: list[int] = []
    provider_conflicts: list[int] = []
    for match in matches:
        context = db.query(MatchCompetitionContext).filter(
            MatchCompetitionContext.match_id == match.id,
        ).one_or_none()
        decision_at = min(match.match_date, cutoff) if match.match_date else cutoff
        state = resolve_domestic_cup_match_state(
            db, match, context, as_of=decision_at,
        )
        competition_counts[match.league] += 1
        if state is None:
            state_counts["UNAVAILABLE"] += 1
            continue
        state_counts[state.tie_state] += 1
        status_counts[state.resolution_status] += 1
        reason_counts.update(state.reason_codes)
        if state.tie_state == "TWO_LEG_SECOND_AGGREGATE_UNAVAILABLE":
            aggregate_unavailable.append(int(match.id))
        if any("PROVIDER_" in reason and "_CONFLICT" in reason for reason in state.reason_codes):
            provider_conflicts.append(int(match.id))

    observations = db.query(DomesticCupMatchStateObservation).all()
    snapshots = db.query(DomesticCupMatchStateShadowSnapshot).all()
    results = db.query(DomesticCupMatchStateShadowResult).count()
    production_violations = [
        row.id for row in snapshots
        if row.production_allowed or row.used_for_final_prediction
    ]
    return {
        "audit_as_of": cutoff.isoformat(),
        "registered_domestic_cups": len(DOMESTIC_CUP_NAMES),
        "matches": len(matches),
        "competition_counts": dict(sorted(competition_counts.items())),
        "state_counts": dict(sorted(state_counts.items())),
        "resolution_status_counts": dict(sorted(status_counts.items())),
        "reason_counts": dict(sorted(reason_counts.items())),
        "aggregate_unavailable_match_ids": aggregate_unavailable,
        "provider_conflict_match_ids": provider_conflicts,
        "observation_counts": {
            "total": len(observations),
            "forward_pit": sum(row.evidence_mode == "FORWARD_PIT" for row in observations),
            "reconstructed": sum(row.evidence_mode == "RECONSTRUCTED" for row in observations),
            "explicit_regulation_score": sum(
                row.regulation_home_score is not None
                and row.regulation_away_score is not None
                and row.result_period_status != "UNKNOWN"
                for row in observations
            ),
        },
        "shadow": {
            "snapshots": len(snapshots),
            "eligible": sum(row.eligible for row in snapshots),
            "settled": results,
            "status_counts": dict(sorted(Counter(
                row.status for row in snapshots
            ).items())),
            "production_boundary_violations": production_violations,
        },
        "healthy": not production_violations,
        "production_effect": "NONE",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", default=None)
    args = parser.parse_args(argv)
    db = SessionLocal()
    try:
        report = audit_match_states(
            db,
            as_of=datetime.fromisoformat(args.as_of) if args.as_of else None,
        )
    finally:
        db.close()
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0 if report["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
