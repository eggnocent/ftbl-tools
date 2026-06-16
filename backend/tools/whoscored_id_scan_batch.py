"""Batch CLI for WhoScored ID-only discovery scanner."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from backend.models.database import SessionLocal, init_db, WhoScoredMatch, WhoScoredTeam
from backend.services.whoscored_id_scanner import LeagueScanSeed, WhoscoredIdScanner


def _active_ids(session, model, league_key: str) -> set[int]:
    column = model.whoscored_match_id if model is WhoScoredMatch else model.whoscored_team_id
    query = session.query(column).filter(model.league_key_internal == league_key, column.isnot(None))
    if hasattr(model, "scan_status"):
        query = query.filter(model.scan_status != "STALE")
    return {int(row[0]) for row in query.all() if row[0] is not None}


def _build_seed(item: dict[str, Any]) -> LeagueScanSeed:
    return LeagueScanSeed(
        league_key_internal=item["league_key_internal"],
        country=item.get("country"),
        competition_name=item.get("competition_name"),
        season=item.get("season"),
        seed_url=item.get("seed_url"),
        scan_teams=item.get("scan_teams", True),
        scan_matches=item.get("scan_matches", True),
        scan_stages=item.get("scan_stages", True),
        expected_teams=item.get("expected_teams"),
        expected_matches=item.get("expected_matches"),
        expected_matches_mode=item.get("expected_matches_mode"),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch WhoScored ID-only scanner")
    parser.add_argument("--config", required=True)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--retry", type=int, default=2)
    parser.add_argument("--backoff-seconds", type=float, default=3.0)
    args = parser.parse_args()

    payload = json.loads(Path(args.config).read_text(encoding="utf-8"))
    leagues = payload if isinstance(payload, list) else payload.get("leagues", [])
    init_db()
    scanner = WhoscoredIdScanner(headless=not args.headed)
    session = SessionLocal()
    results = []
    started = time.time()
    try:
        for item in leagues:
            league_key = item.get("league_key_internal")
            if item.get("enabled") is False:
                disabled_status = item.get("disabled_reason") or item.get("status") or "DISABLED"
                results.append({
                    "league_key_internal": league_key,
                    "ok": False,
                    "skipped": True,
                    "status": disabled_status,
                    "reason": item.get("notes") or item.get("reason") or disabled_status,
                })
                continue
            if not item.get("seed_url"):
                results.append({
                    "league_key_internal": league_key,
                    "ok": False,
                    "skipped": True,
                    "status": "MISSING_SEED_URL",
                    "reason": "seed_url is required for execution",
                })
                continue

            seed = _build_seed(item)
            before_teams = _active_ids(session, WhoScoredTeam, seed.league_key_internal)
            before_matches = _active_ids(session, WhoScoredMatch, seed.league_key_internal)
            last_error = None
            for attempt in range(args.retry + 1):
                try:
                    result = scanner.scan_league(session, seed)
                    after_teams = _active_ids(session, WhoScoredTeam, seed.league_key_internal)
                    after_matches = _active_ids(session, WhoScoredMatch, seed.league_key_internal)
                    payload_out = result.__dict__
                    payload_out.update({
                        "ok": not result.warnings,
                        "attempts": attempt + 1,
                        "teams_inserted": len(after_teams - before_teams),
                        "teams_existing_or_updated": max(result.teams_found - len(after_teams - before_teams), 0),
                        "matches_inserted": len(after_matches - before_matches),
                        "matches_existing_or_updated": max(result.matches_found - len(after_matches - before_matches), 0),
                        "unchanged": None,
                        "failed": 0,
                    })
                    results.append(payload_out)
                    break
                except Exception as exc:  # pragma: no cover - exercised in live runs
                    session.rollback()
                    last_error = str(exc)
                    if attempt < args.retry:
                        time.sleep(args.backoff_seconds * (attempt + 1))
                    else:
                        results.append({
                            "league_key_internal": seed.league_key_internal,
                            "ok": False,
                            "failed": 1,
                            "status": "REQUEST_FAILED",
                            "error": last_error,
                            "attempts": attempt + 1,
                        })
        print(json.dumps({"elapsed_seconds": round(time.time() - started, 3), "results": results}, ensure_ascii=False, indent=2, default=str))
    finally:
        session.close()


if __name__ == "__main__":
    main()
