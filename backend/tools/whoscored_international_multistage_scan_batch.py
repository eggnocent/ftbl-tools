"""Batch WhoScored international multi-stage ID discovery."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from backend.models.database import SessionLocal, WhoScoredTeam, init_db
from backend.services.whoscored_id_scanner import (
    LeagueScanSeed,
    StageCandidate,
    WhoscoredInternationalIdScanner,
    audit_id_scan,
    normalize_international_seed,
)


MULTI_STAGE_COVERAGE_KEYS = {
    "uefa.wc_qualifiers",
    "conmebol.wc_qualifiers",
    "concacaf.wc_qualifiers",
    "afc.wc_qualifiers",
    "caf.wc_qualifiers",
    "uefa.nations",
    "concacaf.nations",
    "uefa.euro",
    "conmebol.copa_america",
    "caf.afcon",
    "afc.asian_cup",
}


def _build_seed(item: dict[str, Any], seed_url: str | None = None) -> LeagueScanSeed:
    return normalize_international_seed(LeagueScanSeed(
        league_key_internal=item["competition_key_internal"],
        country=item.get("region_name") or item.get("country") or "International",
        competition_name=item.get("competition_name"),
        season=item.get("season"),
        seed_url=seed_url or item.get("seed_url"),
        scan_teams=item.get("scan_teams", True),
        scan_matches=item.get("scan_matches", True),
        scan_stages=item.get("scan_stages", True),
        competition_type=item.get("competition_type") or "international",
        season_completeness=item.get("season_completeness") or "UNKNOWN_OR_DYNAMIC",
        is_national_team=True,
        confederation=item.get("confederation"),
    ))


def _stage_payload(stage: StageCandidate, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    detail = detail or {}
    teams = detail.get("teams") or {}
    matches = detail.get("matches") or {}
    return {
        "stage_id": stage.stage_id,
        "stage_name": stage.stage_name,
        "stage_slug": stage.stage_slug,
        "stage_type": _stage_type(stage),
        "url": stage.url,
        "teams_count": teams.get("found", 0),
        "matches_count": matches.get("found_matches", 0),
        "scan_status": (detail.get("stages") or {}).get("scan_status") or "PENDING_MORE_STAGES",
        "fixture_count_status": detail.get("fixture_count_status"),
    }


def _stage_type(stage: StageCandidate) -> str | None:
    text = " ".join(str(x or "") for x in [stage.stage_name, stage.stage_slug]).lower()
    if "group" in text:
        return "group"
    if "round" in text:
        return "round"
    if any(token in text for token in ("semi", "final", "quarter", "playoff", "play-off")):
        return "knockout"
    return None


def _is_composite_stage(stage: StageCandidate) -> bool:
    text = " ".join(str(x or "") for x in [stage.stage_name, stage.stage_slug]).lower()
    return any(token in text for token in ("grp. stages", "group stages", "group stage"))


def _coverage_status(stages: list[dict[str, Any]], discovered_count: int) -> str:
    scannable = [
        stage for stage in stages
        if stage.get("scan_status") not in {"DISCOVERED_COMPOSITE_STAGE", "SKIPPED_CONFIGURED_STAGE"}
    ]
    scanned = [stage for stage in scannable if stage.get("matches_count", 0) > 0]
    if len(scannable) <= 1 and scanned:
        return "OK_STAGE_ONLY"
    if scanned and len(scanned) == len(scannable):
        return "OK_MULTI_STAGE"
    if scanned:
        return "WARN_PARTIAL_TOURNAMENT"
    return "PENDING_MORE_STAGES"


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch WhoScored international multi-stage scanner")
    parser.add_argument("--config", required=True)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--retry", type=int, default=2)
    parser.add_argument("--backoff-seconds", type=float, default=3.0)
    parser.add_argument("--include-disabled", action="store_true")
    parser.add_argument("--discover-only", action="store_true")
    parser.add_argument("--max-stages-per-competition", type=int)
    parser.add_argument("--competition-keys")
    args = parser.parse_args()

    payload = json.loads(Path(args.config).read_text(encoding="utf-8"))
    competitions = payload if isinstance(payload, list) else payload.get("competitions", [])

    init_db()
    scanner = WhoscoredInternationalIdScanner(headless=not args.headed)
    session = SessionLocal()
    started = time.time()
    results = []
    requested_keys = {
        key.strip()
        for key in (args.competition_keys or "").split(",")
        if key.strip()
    }
    try:
        for item in competitions:
            key = item.get("competition_key_internal")
            if key not in MULTI_STAGE_COVERAGE_KEYS:
                continue
            if requested_keys and key not in requested_keys:
                continue
            print(f"[multi-stage] competition={key} status=discovering", file=sys.stderr, flush=True)
            if not item.get("seed_url") or (item.get("enabled") is False and not args.include_disabled):
                results.append({
                    "competition_key_internal": key,
                    "competition_name": item.get("competition_name"),
                    "season": item.get("season"),
                    "status": item.get("disabled_reason") or "SEED_URL_NOT_CONFIRMED",
                    "stages_found": 0,
                    "teams_unique": 0,
                    "matches_total": 0,
                    "stages": [],
                    "notes": item.get("notes"),
                })
                continue

            discovery_seed = _build_seed(item)
            stages = scanner.discover_competition_stages(discovery_seed)
            if args.max_stages_per_competition is not None:
                stages = stages[: args.max_stages_per_competition]
            print(
                f"[multi-stage] competition={key} stages_found={len(stages)} discover_only={args.discover_only}",
                file=sys.stderr,
                flush=True,
            )
            if not stages:
                results.append({
                    "competition_key_internal": key,
                    "competition_name": item.get("competition_name"),
                    "season": item.get("season"),
                    "status": "PENDING_MORE_STAGES",
                    "stages_found": 0,
                    "teams_unique": 0,
                    "matches_total": 0,
                    "stages": [],
                    "notes": "No stage URLs discovered from the configured seed URL.",
                })
                continue

            stage_results = []
            for stage in stages:
                print(
                    f"[multi-stage] competition={key} stage_id={stage.stage_id} status={'discovered' if args.discover_only else 'scanning'}",
                    file=sys.stderr,
                    flush=True,
                )
                if args.discover_only:
                    stage_results.append(_stage_payload(stage))
                    continue
                if str(stage.stage_id) in {str(value) for value in item.get("skip_stage_ids", [])}:
                    stage_results.append({
                        "stage_id": stage.stage_id,
                        "stage_name": stage.stage_name,
                        "stage_slug": stage.stage_slug,
                        "stage_type": _stage_type(stage) or "aggregate",
                        "url": stage.url,
                        "teams_count": 0,
                        "matches_count": 0,
                        "scan_status": "SKIPPED_CONFIGURED_STAGE",
                        "fixture_count_status": None,
                    })
                    continue
                if _is_composite_stage(stage):
                    stage_results.append({
                        "stage_id": stage.stage_id,
                        "stage_name": stage.stage_name,
                        "stage_slug": stage.stage_slug,
                        "stage_type": _stage_type(stage) or "aggregate",
                        "url": stage.url,
                        "teams_count": 0,
                        "matches_count": 0,
                        "scan_status": "DISCOVERED_COMPOSITE_STAGE",
                        "fixture_count_status": None,
                    })
                    continue
                stage_seed = _build_seed(item, stage.url)
                last_error = None
                for attempt in range(args.retry + 1):
                    try:
                        result = scanner.scan_competition(session, stage_seed)
                        audit = audit_id_scan(session, stage_seed.league_key_internal, result.season_id or stage_seed.season)
                        detail = next(
                            (
                                row for row in audit.get("details", [])
                                if str(row.get("stage_id")) == str(result.stage_id or stage.stage_id)
                            ),
                            (audit.get("details") or [{}])[0],
                        )
                        stage_results.append(_stage_payload(stage, detail))
                        break
                    except Exception as exc:  # pragma: no cover - live network path
                        session.rollback()
                        last_error = str(exc)
                        if attempt < args.retry:
                            time.sleep(args.backoff_seconds * (attempt + 1))
                        else:
                            stage_results.append({
                                "stage_id": stage.stage_id,
                                "stage_name": stage.stage_name,
                                "stage_slug": stage.stage_slug,
                                "stage_type": _stage_type(stage),
                                "url": stage.url,
                                "teams_count": 0,
                                "matches_count": 0,
                                "scan_status": "FAILED_STAGE_EXTRACTION",
                                "fixture_count_status": None,
                                "error": last_error,
                            })

            audit = audit_id_scan(session, key)
            total_matches = 0
            for detail in audit.get("details", []):
                total_matches += int((detail.get("matches") or {}).get("found_matches") or 0)
            teams_unique = session.query(WhoScoredTeam.whoscored_team_id).filter(
                WhoScoredTeam.provider == "whoscored",
                WhoScoredTeam.league_key_internal == key,
                (WhoScoredTeam.scan_status.is_(None)) | (WhoScoredTeam.scan_status != "STALE"),
            ).distinct().count()
            results.append({
                "competition_key_internal": key,
                "competition_name": item.get("competition_name"),
                "season": item.get("season"),
                "tournament_id": stages[0].tournament_id,
                "season_id": stages[0].season_id,
                "stages_found": len(stages),
                "teams_unique": teams_unique,
                "matches_total": total_matches,
                "status": _coverage_status(stage_results, len(stages)),
                "stages": stage_results,
                "notes": "Multi-stage discovery scanned all stage URLs discovered from the configured seed URL.",
            })
        print(json.dumps({"elapsed_seconds": round(time.time() - started, 3), "results": results}, ensure_ascii=False, indent=2, default=str))
    finally:
        session.close()


if __name__ == "__main__":
    main()
