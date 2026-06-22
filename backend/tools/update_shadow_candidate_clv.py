"""
Update Shadow Candidate CLV — Phase 27 / Phase 36.

Updates closing odds + CLV for shadow evidence rows where closing_odds is
not yet recorded. Only processes rows where kickoff_at is in the past.

CLV formula:
  clv = closing_devig_implied_prob - snapshot_devig_implied_prob

CLV > 0 = odds moved in our favour after entry (closing market agrees more with model).
CLV < 0 = odds moved against us (market corrected after our entry).

CLV status codes (Phase 36 additions in bold):
  CLV_POSITIVE_ODDS_MOVED_AWAY        (closing implied < entry implied → odds drifted up)
  CLV_NEGATIVE_ODDS_MOVED_TOWARDS     (closing implied > entry implied → odds shortened)
  CLV_ZERO                            (closing == entry, but two distinct snapshots exist)
  **CLV_UNINFORMATIVE_SINGLE_SNAPSHOT** (only one snapshot available; clv_informative=False)
  CLV_MISSING_CLOSING_ODDS
  CLV_COMPUTE_ERROR

SINGLE_BOOK policy (1xBet only):
  With a single bookmaker and no second odds pull, the "closing" odds are just
  the same pre-kickoff snapshot re-read from the DB. In this case:
    - clv_status = CLV_UNINFORMATIVE_SINGLE_SNAPSHOT
    - clv_informative = False
  This is NOT a data error — it documents the known limitation accurately.
  CLV is informative only when closing_snapshot_at > snapshot_at + a meaningful gap
  (i.e., a second real-time odds pull was made after entry).

Usage:
  PYTHONPATH=. venv/bin/python -m backend.tools.update_shadow_candidate_clv \\
    --candidate-contract shadow_v2_pit_candidate_v1 \\
    --output-json /tmp/shadow_candidate_clv_update.json

Guardrails: no Prediction writes, no Match.best_bet, no LLM, no calibration.
"""
from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    from backend.services.odds_service import get_odds_summary
except ImportError:
    get_odds_summary = None  # type: ignore

_CANDIDATE_ID = "shadow_v2_pit_candidate_v1"
_CLOSING_WINDOW_BEFORE_KO_HOURS = 2.0  # odds within 2h before KO = closing
# Phase 36: if entry and closing snapshot are within this many minutes,
# treat as same snapshot (no meaningful market movement observable).
_SINGLE_SNAPSHOT_THRESHOLD_MINUTES = 30


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def run(
    candidate_contract: str = _CANDIDATE_ID,
    output_json: str | None = None,
) -> dict:
    """Update CLV for evidence rows with kicked-off matches. No Prediction writes."""
    import backend.tools.update_shadow_candidate_clv as _self
    from backend.models.database import (
        SessionLocal, GraphShadowCandidateEvidence)

    db = SessionLocal()
    now = datetime.now(timezone.utc)
    updated = 0
    missing_odds = 0
    errors = 0
    clv_informative_count = 0
    clv_uninformative_count = 0
    results: list[dict] = []

    try:
        # Find evidence rows needing CLV update
        rows = db.query(GraphShadowCandidateEvidence).filter(
            GraphShadowCandidateEvidence.candidate_id == candidate_contract,
            GraphShadowCandidateEvidence.closing_odds.is_(None),
            GraphShadowCandidateEvidence.kickoff_at.isnot(None),
            GraphShadowCandidateEvidence.excluded_from_metrics.is_(False),
        ).all()

        for ev in rows:
            # Primary guard: only update CLV after match has begun. Use match
            # status rather than kickoff_at because scores can be scraped before
            # the scheduled kickoff time passes in wall-clock (early finish, TZ
            # differences between DB and system clock).
            _match_for_clv = None
            try:
                from backend.models.database import Match as _Match
                _match_for_clv = db.query(_Match).filter(_Match.id == ev.match_id).first()
            except Exception:
                pass
            _match_started = (
                _match_for_clv is not None
                and _match_for_clv.status in ("finished", "in_progress", "halftime")
            )
            kickoff = _aware(ev.kickoff_at)
            if not _match_started and (kickoff is None or kickoff > now):
                continue  # not yet kicked off

            # Get closing odds (current DB odds; for a pre-kickoff freeze, these
            # are the last odds saved — treated as closing proxy)
            try:
                odds_sum = _self.get_odds_summary(ev.match_id, db)
            except Exception as e:
                errors += 1
                results.append({"evidence_id": ev.id, "match_id": ev.match_id,
                                 "status": "CLV_COMPUTE_ERROR", "error": str(e)})
                continue

            if not odds_sum:
                missing_odds += 1
                ev.clv_status = "CLV_MISSING_CLOSING_ODDS"
                ev.updated_at = now.replace(tzinfo=None)
                results.append({"evidence_id": ev.id, "match_id": ev.match_id,
                                 "status": "CLV_MISSING_CLOSING_ODDS"})
                continue

            # Extract closing implied for our market/selection
            closing_devig = _extract_implied(odds_sum, ev.market, ev.selection, ev.line)
            if closing_devig is None:
                missing_odds += 1
                ev.clv_status = "CLV_MISSING_CLOSING_ODDS"
                ev.updated_at = now.replace(tzinfo=None)
                results.append({"evidence_id": ev.id, "match_id": ev.match_id,
                                 "status": "CLV_MISSING_CLOSING_ODDS",
                                 "market": ev.market, "selection": ev.selection})
                continue

            closing_raw = _extract_raw_odds(odds_sum, ev.market, ev.selection, ev.line)
            snap_devig = ev.devig_implied_prob or 0.0

            clv = round(closing_devig - snap_devig, 4)

            # Phase 36: detect single-snapshot uninformative CLV.
            # If the entry snapshot and closing fetch are within the threshold,
            # or if the odds are identical (re-read of same DB odds), the CLV
            # does NOT reflect any real market movement — label it explicitly.
            entry_snap = _aware(ev.snapshot_at)
            snapshot_gap_min = (
                (now - entry_snap).total_seconds() / 60
                if entry_snap else None
            )
            same_odds = (
                closing_raw is not None
                and ev.raw_odds is not None
                and abs(closing_raw - ev.raw_odds) < 0.001
            )
            single_snapshot = same_odds or (
                snapshot_gap_min is not None
                and snapshot_gap_min < _SINGLE_SNAPSHOT_THRESHOLD_MINUTES
            )

            if single_snapshot:
                clv_status = "CLV_UNINFORMATIVE_SINGLE_SNAPSHOT"
                clv_informative = False
                clv_uninformative_count += 1
            elif clv > 0:
                clv_status = "CLV_POSITIVE_ODDS_MOVED_AWAY"
                clv_informative = True
                clv_informative_count += 1
            elif clv < 0:
                clv_status = "CLV_NEGATIVE_ODDS_MOVED_TOWARDS"
                clv_informative = True
                clv_informative_count += 1
            else:
                clv_status = "CLV_ZERO"
                clv_informative = True   # two distinct snapshots, market stable
                clv_informative_count += 1

            ev.closing_odds = closing_raw
            ev.closing_snapshot_at = now.replace(tzinfo=None)
            ev.closing_devig_implied_prob = round(closing_devig, 4)
            ev.clv = clv
            ev.clv_status = clv_status
            ev.updated_at = now.replace(tzinfo=None)
            updated += 1
            results.append({
                "evidence_id":        ev.id,
                "match_id":           ev.match_id,
                "fixture":            ev.fixture,
                "market":             ev.market,
                "selection":          ev.selection,
                "entry_implied":      snap_devig,
                "entry_snapshot_at":  ev.snapshot_at.isoformat() if ev.snapshot_at else None,
                "closing_implied":    round(closing_devig, 4),
                "closing_snapshot_at": now.isoformat(),
                "entry_odds":         ev.raw_odds,
                "closing_odds":       closing_raw,
                "odds_movement":      round((closing_raw or 0) - (ev.raw_odds or 0), 4),
                "clv":                clv,
                "clv_status":         clv_status,
                "clv_informative":    clv_informative,
                "single_snapshot":    single_snapshot,
                "snapshot_gap_minutes": round(snapshot_gap_min, 1) if snapshot_gap_min is not None else None,
                "reason": (
                    "Only one valid pre-kickoff snapshot available (same 1xBet odds re-read)"
                    if single_snapshot else None
                ),
            })

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[clv-update] error: {e}", exc_info=True)
        raise
    finally:
        db.close()

    out = {
        "tool": "update_shadow_candidate_clv",
        "candidate_id": candidate_contract,
        "bookmaker": "1xBet",
        "rows_checked": len(rows) if "rows" in dir() else 0,
        "updated": updated,
        "missing_closing_odds": missing_odds,
        "errors": errors,
        # Phase 36 — CLV quality summary
        "clv_quality": {
            "clv_informative_count":                 clv_informative_count,
            "clv_uninformative_single_snapshot_count": clv_uninformative_count,
            "clv_missing_count":                     missing_odds,
            "note": (
                "SINGLE_BOOK policy (1xBet only): CLV is informative only when "
                "a second real-time odds pull was made after entry. "
                "CLV_UNINFORMATIVE_SINGLE_SNAPSHOT = known limitation, not an error."
            ),
        },
        "results": results,
        "production_write": False,
        "used_for_final_prediction": False,
        "llm_guardrail": {"uses_llm": False, "llm_call_count": 0, "status": "OK_NO_LLM"},
    }
    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[clv-update] Written to {output_json}")
    return out


def _extract_implied(odds_sum: dict, market: str, selection: str,
                      line: float | None) -> float | None:
    """Extract de-vig implied probability for our market/selection."""
    if market == "1x2":
        h2h = odds_sum.get("h2h", {})
        key = {"Home": "implied_home", "Draw": "implied_draw",
               "Away": "implied_away"}.get(selection)
        return h2h.get(key)
    if market == "over_under":
        totals = odds_sum.get("totals", {})
        if selection.startswith("Under"):
            return totals.get("implied_under")
        return totals.get("implied_over")
    if market == "btts":
        btts = odds_sum.get("btts", {})
        if selection == "Yes":
            return btts.get("implied_yes")
        return btts.get("implied_no")
    return None


def _extract_raw_odds(odds_sum: dict, market: str, selection: str,
                       line: float | None) -> float | None:
    if market == "1x2":
        h2h = odds_sum.get("h2h", {})
        key = {"Home": "home", "Draw": "draw", "Away": "away"}.get(selection)
        return h2h.get(key)
    if market == "over_under":
        totals = odds_sum.get("totals", {})
        return totals.get("under") if selection.startswith("Under") else totals.get("over")
    if market == "btts":
        btts = odds_sum.get("btts", {})
        return btts.get("home_odds") if selection == "Yes" else btts.get("away_odds")
    return None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Update Shadow Candidate CLV (Phase 27)")
    ap.add_argument("--candidate-contract", default=_CANDIDATE_ID)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(candidate_contract=args.candidate_contract, output_json=args.output_json)
    if not args.quiet:
        print(json.dumps({k: v for k, v in out.items() if k != "results"}, indent=2, default=str))


if __name__ == "__main__":
    main()
