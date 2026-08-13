"""Read-only Case 2 evaluator for exact, settlement-aware LLM signals.

This intentionally conditions on contract class plus model EV/price edge, not
on a generic "probability".  Full-win probability is not comparable between a
binary half-line, an integer refund line, and a quarter-line split contract.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Any

from backend.core.bet_candidate import realized_candidate_settlement
from backend.models.database import LLMMarketCandidateSnapshot, Match, SessionLocal, engine


def _bucket(value: float | None, width: float = 0.025) -> str:
    if value is None or not math.isfinite(value):
        return "unknown"
    floor = math.floor(value / width) * width
    return f"{floor:+.3f}..{floor + width:+.3f}"


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 8) if values else None


def _settlement(candidate: dict[str, Any], match: Match) -> str | None:
    if match.status != "finished" or match.home_score is None or match.away_score is None:
        return None
    return realized_candidate_settlement(
        candidate, home_score=int(match.home_score), away_score=int(match.away_score),
    )


def _net_return(outcome: str | None, odds: Any) -> float | None:
    try:
        odds = float(odds)
    except (TypeError, ValueError):
        return None
    if odds <= 1.0 or outcome is None:
        return None
    return {
        "win": odds - 1.0, "half_win": 0.5 * (odds - 1.0), "push": 0.0,
        "half_loss": -0.5, "loss": -1.0,
    }.get(outcome)


def evaluate() -> dict[str, Any]:
    # Read-only tool: deployment/startup owns schema creation.  A missing table
    # is an observable readiness state, never a reason for this evaluator to
    # mutate a user database.
    from sqlalchemy import inspect
    if "llm_market_candidate_snapshots" not in inspect(engine).get_table_names():
        return {
            "status": "SCHEMA_NOT_READY",
            "reason": "llm_market_candidate_snapshots is absent; run the normal application schema migration/startup first",
            "cohorts": [],
        }
    db = SessionLocal()
    try:
        cohorts: dict[tuple[str, str, str, str, str], dict[str, Any]] = defaultdict(
            lambda: {"n": 0, "settled_n": 0, "assessments": Counter(), "settlements": Counter(), "returns": [], "ev": [], "price_edge": []}
        )
        integrity = Counter()
        evidence_observability: dict[str, Counter] = defaultdict(Counter)
        for row, match in db.query(LLMMarketCandidateSnapshot, Match).join(
            Match, Match.id == LLMMarketCandidateSnapshot.match_id
        ).all():
            candidate, assessment = row.candidate_json or {}, row.assessment_json or {}
            treatment = row.treatment_identity_json or {}
            treatment_id = str(treatment.get("treatment_id") or "unknown")
            obs = evidence_observability[treatment_id]
            obs["assessments"] += 1
            status = str(row.validation_status or "UNKNOWN")
            if status != "VALID":
                obs["invalid_evidence"] += 1
            if status == "EVIDENCE_LOOKAHEAD_VIOLATION":
                obs["lookahead_violations"] += 1
            if status in {"EVIDENCE_CLAIM_MISMATCH", "EVIDENCE_INSUFFICIENT", "EVIDENCE_MISSING"}:
                obs["unsupported_or_insufficient_claims"] += 1
            if status == "EVIDENCE_INVALID":
                obs["schema_or_evidence_failures"] += 1
            for claim in assessment.get("claims") or []:
                if isinstance(claim, dict) and claim.get("claim_code"):
                    obs[f"claim:{claim['claim_code']}"] += 1
            required = {"market_candidate_id", "candidate_evaluation_id", "candidate_id", "settlement_probabilities", "python_expected_return"}
            if not required.issubset(candidate):
                integrity["LEGACY_OR_INCOMPLETE_CANDIDATE"] += 1
                continue
            if candidate.get("candidate_id") != candidate.get("candidate_evaluation_id"):
                integrity["LLM_CANDIDATE_MISMATCH"] += 1
                continue
            if row.validation_status == "LLM_MARKET_MUTATION_VIOLATION":
                integrity["LLM_MARKET_MUTATION_VIOLATION"] += 1
                continue
            ev = candidate.get("python_expected_return")
            price_edge = candidate.get("python_price_edge")
            key = (
                treatment_id,
                str(candidate.get("market")), str(candidate.get("settlement_class")),
                _bucket(float(ev) if ev is not None else None),
                _bucket(float(price_edge) if price_edge is not None else None),
            )
            bucket = cohorts[key]
            bucket["n"] += 1
            bucket["assessments"][assessment.get("assessment", "unavailable")] += 1
            bucket["ev"].append(float(ev))
            if price_edge is not None:
                bucket["price_edge"].append(float(price_edge))
            outcome = _settlement(candidate, match)
            pnl = _net_return(outcome, candidate.get("odds"))
            if outcome is not None and pnl is not None:
                bucket["settled_n"] += 1
                bucket["settlements"][outcome] += 1
                bucket["returns"].append(pnl)
        return {
            "status": "DESCRIPTIVE_ONLY_SHADOW",
            "unit": "raw candidate-bound assessment conditional on settlement class and Python EV/price-edge buckets",
            "integrity": dict(integrity),
            "evidence_observability": {
                treatment_id: {
                    **dict(counter),
                    "invalid_evidence_rate": round(counter["invalid_evidence"] / counter["assessments"], 8) if counter["assessments"] else None,
                    "unsupported_claim_rate": round(counter["unsupported_or_insufficient_claims"] / counter["assessments"], 8) if counter["assessments"] else None,
                    "lookahead_violation_rate": round(counter["lookahead_violations"] / counter["assessments"], 8) if counter["assessments"] else None,
                    "schema_failure_rate": round(counter["schema_or_evidence_failures"] / counter["assessments"], 8) if counter["assessments"] else None,
                }
                for treatment_id, counter in evidence_observability.items()
            },
            "cohorts": [
                {
                    "treatment_id": key[0], "market": key[1], "settlement_class": key[2], "python_ev_bucket": key[3],
                    "python_price_edge_bucket": key[4], "n": value["n"], "settled_n": value["settled_n"],
                    "assessments": dict(value["assessments"]), "settlement_distribution": dict(value["settlements"]),
                    "realized_return_per_unit": _mean(value["returns"]), "python_ev_mean": _mean(value["ev"]),
                    "python_price_edge_mean": _mean(value["price_edge"]),
                    "uncertainty": "descriptive only; no significance or promotion claim",
                }
                for key, value in sorted(cohorts.items())
            ],
        }
    finally:
        db.close()


if __name__ == "__main__":
    import json
    print(json.dumps(evaluate(), indent=2))
