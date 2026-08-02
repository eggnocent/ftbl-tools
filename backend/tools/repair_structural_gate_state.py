"""Audit and repair stored predictions that violate structural gate invariants.

Default mode is read-only.  ``--apply`` clears invalid value-bet flags and
suppresses a persisted Best Bet when it points to a gated prediction.  With
``--regenerate-upcoming``, affected non-finished matches are regenerated only
after the derived-state repair has committed.
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

# API startup loads .env before importing the LLM provider.  This standalone
# tool must do the same, otherwise it can silently select the legacy Ollama
# fallback instead of the configured production OpenAI model.
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from backend.models.database import Match, Prediction, SessionLocal
from backend.services.prediction_service import PredictionService


def _normalise(value: str | None) -> str:
    return " ".join((value or "").lower().split())


def _best_bet_targets_gated(match: Match, predictions: list[Prediction]) -> tuple[bool, dict | None]:
    if not match.best_bet:
        return False, None
    try:
        best_bet = json.loads(match.best_bet)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False, None
    if not isinstance(best_bet, dict):
        return False, None
    market = best_bet.get("market")
    selection = _normalise(best_bet.get("selection"))
    for prediction in predictions:
        if (prediction.is_gated
                and prediction.prediction_type == market
                and _normalise(prediction.prediction_value) == selection):
            return True, best_bet
    return False, best_bet


def audit_or_repair(
    *,
    apply: bool = False,
    regenerate_upcoming: bool = False,
    match_id: int | None = None,
    limit: int | None = None,
    model: str | None = None,
) -> dict:
    """Return an audit report; optionally repair and regenerate affected matches."""
    db = SessionLocal()
    try:
        # Only these two persisted states can violate this repair contract.
        # Scanning every Match and issuing one Prediction query each makes the
        # tool unusable on the historical database (~40k matches).
        gated_value_match_ids = {
            row[0] for row in db.query(Prediction.match_id).filter(
                Prediction.is_gated.is_(True),
                Prediction.is_value_bet.is_(True),
            ).distinct().all()
        }
        stored_best_bet_match_ids = {
            row[0] for row in db.query(Match.id).filter(Match.best_bet.isnot(None)).all()
        }
        candidate_match_ids = gated_value_match_ids | stored_best_bet_match_ids

        query = db.query(Match)
        if match_id is not None:
            # A targeted verification must work even after a successful repair,
            # when the match is no longer part of the candidate set.
            query = query.filter(Match.id == match_id)
        else:
            query = query.filter(Match.id.in_(candidate_match_ids))
        query = query.order_by(Match.match_date.asc(), Match.id.asc())
        matches = query.all()
        if limit is not None:
            matches = matches[:max(0, limit)]

        report: dict = {
            "scanned_matches": len(matches),
            "gated_value_bets": [],
            "gated_best_bets": [],
            "repaired_value_bets": 0,
            "repaired_best_bets": 0,
            "regenerated_match_ids": [],
            "regeneration_failures": [],
            "skipped_finished_match_ids": [],
        }
        affected_upcoming: set[int] = set()
        predictions_by_match: dict[int, list[Prediction]] = defaultdict(list)
        if matches:
            for prediction in db.query(Prediction).filter(
                Prediction.match_id.in_([match.id for match in matches])
            ).all():
                predictions_by_match[prediction.match_id].append(prediction)

        for match in matches:
            predictions = predictions_by_match[match.id]
            gated_value_rows = [p for p in predictions if p.is_gated and p.is_value_bet]
            for prediction in gated_value_rows:
                report["gated_value_bets"].append({
                    "match_id": match.id,
                    "prediction_type": prediction.prediction_type,
                    "prediction_value": prediction.prediction_value,
                    "edge": prediction.value_bet_edge,
                })
                if apply:
                    prediction.is_value_bet = False
                    report["repaired_value_bets"] += 1

            bad_best_bet, best_bet = _best_bet_targets_gated(match, predictions)
            if bad_best_bet:
                report["gated_best_bets"].append({
                    "match_id": match.id,
                    "best_bet": best_bet,
                })
                if apply:
                    match.best_bet = None
                    match.best_bet_suppressed = json.dumps({
                        "candidate": best_bet,
                        "blocking_reason_codes": ["MARKET_STRUCTURALLY_GATED_REPAIR"],
                        "repaired_at": datetime.now(timezone.utc).isoformat(),
                    }, ensure_ascii=False)
                    report["repaired_best_bets"] += 1

            if gated_value_rows or bad_best_bet:
                if match.status == "finished":
                    report["skipped_finished_match_ids"].append(match.id)
                else:
                    affected_upcoming.add(match.id)

        if apply:
            db.commit()

        if apply and regenerate_upcoming:
            for affected_match_id in sorted(affected_upcoming):
                # A fresh session prevents stale ORM state from the repair pass
                # affecting the normal production prediction transaction.
                regeneration_db = SessionLocal()
                try:
                    result = PredictionService(regeneration_db, model=model).predict_by_match_id(
                        affected_match_id,
                        persist=True,
                    )
                    if "error" not in result:
                        report["regenerated_match_ids"].append(affected_match_id)
                    else:
                        report["regeneration_failures"].append({
                            "match_id": affected_match_id,
                            "error": result["error"],
                        })
                finally:
                    regeneration_db.close()

        return report
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Persist derived-state repairs.")
    parser.add_argument(
        "--regenerate-upcoming",
        action="store_true",
        help="After --apply, regenerate affected non-finished matches through production pipeline.",
    )
    parser.add_argument("--match-id", type=int, help="Restrict audit/repair to one match.")
    parser.add_argument("--limit", type=int, help="Maximum matches to scan after ordering.")
    parser.add_argument("--model", help="Optional explicit LLM model for regeneration.")
    args = parser.parse_args()
    if args.regenerate_upcoming and not args.apply:
        parser.error("--regenerate-upcoming requires --apply")
    print(json.dumps(audit_or_repair(
        apply=args.apply,
        regenerate_upcoming=args.regenerate_upcoming,
        match_id=args.match_id,
        limit=args.limit,
        model=args.model,
    ), ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
