"""Batch CLI for WhoScored international/national-team ID discovery."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from backend.models.database import SessionLocal, init_db
from backend.services.whoscored_id_scanner import (
    LeagueScanSeed,
    WhoscoredInternationalIdScanner,
    audit_id_scan,
)


def _build_seed(item: dict[str, Any]) -> LeagueScanSeed:
    return LeagueScanSeed(
        league_key_internal=item["competition_key_internal"],
        country=item.get("region_name") or item.get("country"),
        competition_name=item.get("competition_name"),
        season=item.get("season"),
        seed_url=item.get("seed_url"),
        scan_teams=item.get("scan_teams", True),
        scan_matches=item.get("scan_matches", True),
        scan_stages=item.get("scan_stages", True),
        expected_teams=item.get("expected_teams"),
        expected_matches=None,
        expected_matches_mode="dynamic",
        competition_type=item.get("competition_type") or "international",
        season_completeness=item.get("season_completeness") or "UNKNOWN_OR_DYNAMIC",
        is_national_team=True,
        confederation=item.get("confederation"),
    )


def _disabled_result(item: dict[str, Any]) -> dict[str, Any]:
    status = item.get("disabled_reason") or "SEED_URL_NOT_CONFIRMED"
    return {
        "competition_key_internal": item.get("competition_key_internal"),
        "competition_name": item.get("competition_name"),
        "season": item.get("season"),
        "priority": item.get("priority"),
        "ok": False,
        "skipped": True,
        "status": status,
        "notes": item.get("notes") or item.get("reason") or status,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch WhoScored international ID-only scanner")
    parser.add_argument("--config", required=True)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--retry", type=int, default=2)
    parser.add_argument("--backoff-seconds", type=float, default=3.0)
    args = parser.parse_args()

    payload = json.loads(Path(args.config).read_text(encoding="utf-8"))
    competitions = payload if isinstance(payload, list) else payload.get("competitions", [])

    init_db()
    scanner = WhoscoredInternationalIdScanner(headless=not args.headed)
    session = SessionLocal()
    results = []
    started = time.time()
    try:
        for item in competitions:
            if item.get("enabled") is False or not item.get("seed_url"):
                results.append(_disabled_result(item))
                continue

            seed = _build_seed(item)
            last_error = None
            for attempt in range(args.retry + 1):
                try:
                    result = scanner.scan_competition(session, seed)
                    audit = audit_id_scan(session, seed.league_key_internal, result.season_id or seed.season)
                    detail = audit.get("details", [{}])[0] if audit.get("details") else {}
                    fixture_status = detail.get("fixture_count_status")
                    payload_out = result.__dict__.copy()
                    payload_out.update({
                        "competition_key_internal": seed.league_key_internal,
                        "competition_name": seed.competition_name,
                        "competition_type": seed.competition_type,
                        "season_completeness": seed.season_completeness,
                        "fixture_count_status": fixture_status,
                        "status": fixture_status or ("OK_ID_INTEGRITY" if not result.warnings else "MANUAL_REVIEW_REQUIRED"),
                        "ok": fixture_status == "OK_ID_INTEGRITY" and not result.warnings,
                        "attempts": attempt + 1,
                    })
                    results.append(payload_out)
                    break
                except Exception as exc:  # pragma: no cover - live network path
                    session.rollback()
                    last_error = str(exc)
                    if attempt < args.retry:
                        time.sleep(args.backoff_seconds * (attempt + 1))
                    else:
                        results.append({
                            "competition_key_internal": seed.league_key_internal,
                            "competition_name": seed.competition_name,
                            "season": seed.season,
                            "ok": False,
                            "failed": True,
                            "status": "FAILED_STAGE_EXTRACTION",
                            "error": last_error,
                            "attempts": attempt + 1,
                        })
        print(json.dumps({"elapsed_seconds": round(time.time() - started, 3), "results": results}, ensure_ascii=False, indent=2, default=str))
    finally:
        session.close()


if __name__ == "__main__":
    main()
