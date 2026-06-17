"""Backfill FotMob match provider IDs for ESPN/local matches."""

from __future__ import annotations

import argparse
from datetime import datetime
from typing import Any

from backend.models.database import Match, MatchProviderId, SessionLocal, init_db
from backend.services.match_identity_service import MatchIdentityService
from backend.services.team_identity_service import VERIFIED_STATUSES
from backend.tools.backfill_team_identity_from_espn_matches import is_international_match


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d")


def _candidate_allowed(status: str, write_candidates: bool) -> bool:
    if status == "AUTO_VERIFIED":
        return True
    return write_candidates and status == "CANDIDATE"


def _candidate_name(candidate: dict[str, Any]) -> str | None:
    if candidate.get("provider_match_name"):
        return candidate["provider_match_name"]
    if candidate.get("home_name") and candidate.get("away_name"):
        return f"{candidate['home_name']} - {candidate['away_name']}"
    return None


def _matches_for_backfill(
    db,
    *,
    international_only: bool,
    match_id: str | None,
    league: str | None,
    from_date: datetime | None,
    to_date: datetime | None,
    mode: str,
    limit: int | None,
) -> list[Match]:
    q = db.query(Match)
    if match_id:
        q = q.filter(Match.id == int(match_id))
    if league:
        q = q.filter(Match.league == league)
    if from_date:
        q = q.filter(Match.match_date >= from_date)
    if to_date:
        q = q.filter(Match.match_date < to_date.replace(hour=23, minute=59, second=59))
    rows = q.order_by(Match.match_date.asc(), Match.id.asc()).all()
    if international_only:
        rows = [row for row in rows if is_international_match(row)]
    if mode == "missing_only":
        existing = {
            row.match_id
            for row in db.query(MatchProviderId).filter(
                MatchProviderId.provider == "fotmob",
                MatchProviderId.status.in_(VERIFIED_STATUSES),
            ).all()
        }
        rows = [row for row in rows if str(row.id) not in existing]
    if limit is not None:
        rows = rows[: max(0, int(limit))]
    return rows


def backfill_fotmob_match_ids(
    *,
    db=None,
    international_only: bool = False,
    match_id: str | None = None,
    league: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    mode: str = "missing_only",
    limit: int | None = None,
    dry_run: bool = False,
    write_candidates: bool = False,
) -> dict[str, Any]:
    own_session = db is None
    db = db or SessionLocal()
    try:
        identity = MatchIdentityService(db)
        matches = _matches_for_backfill(
            db,
            international_only=international_only,
            match_id=match_id,
            league=league,
            from_date=_parse_date(from_date),
            to_date=_parse_date(to_date),
            mode=mode,
            limit=limit,
        )

        summary: dict[str, Any] = {
            "scanned_matches": 0,
            "auto_verified_inserted_updated": 0,
            "manual_approved_untouched": 0,
            "candidate_created": 0,
            "rejected": 0,
            "ambiguous": 0,
            "missing": 0,
            "team_mapping_required": 0,
            "dry_run": dry_run,
            "write_candidates": write_candidates,
            "rows": [],
        }

        for match in matches:
            summary["scanned_matches"] += 1
            deps = identity.prepare_fotmob_match_dependencies(match.id)
            if deps.get("status") != "READY":
                summary["team_mapping_required"] += 1
                summary["rows"].append({
                    "match_id": str(match.id),
                    "status": deps.get("status"),
                    "missing": deps.get("missing", []),
                })
                continue

            existing = identity.get_match_provider_mapping(match.id, "fotmob", production_only=False)
            if existing and existing.status == "MANUAL_APPROVED":
                summary["manual_approved_untouched"] += 1
                summary["rows"].append({
                    "match_id": str(match.id),
                    "status": "MANUAL_APPROVED_UNTOUCHED",
                    "provider_match_id": existing.provider_match_id,
                })
                continue
            if existing and existing.status in VERIFIED_STATUSES and mode == "missing_only":
                continue

            candidate = identity.best_fotmob_match_candidate(match.id)
            if not candidate or not candidate.get("provider_match_id"):
                summary["missing"] += 1
                summary["rows"].append({
                    "match_id": str(match.id),
                    "status": "MISSING",
                    "reason": "NO_FOTMOB_CANDIDATE",
                })
                continue

            status = str(candidate.get("status") or "CANDIDATE")
            if status == "REJECTED":
                summary["rejected"] += 1
            if status == "CANDIDATE":
                summary["ambiguous"] += 1

            row_info = {
                "match_id": str(match.id),
                "league": match.league,
                "kickoff": match.match_date.isoformat() if match.match_date else None,
                "home": match.home_team,
                "away": match.away_team,
                "candidate_fotmob_match_id": str(candidate.get("provider_match_id")),
                "score": float(candidate.get("confidence") or 0),
                "status": status,
                "reason": candidate.get("reason"),
                "source": candidate.get("source"),
            }

            if not _candidate_allowed(status, write_candidates):
                row_info["write_status"] = "SKIPPED_NOT_APPROVED"
                summary["rows"].append(row_info)
                continue

            if dry_run:
                if status == "AUTO_VERIFIED":
                    row_info["would_write"] = "AUTO_VERIFIED"
                elif status == "CANDIDATE":
                    row_info["would_write"] = "CANDIDATE"
                row_info["write_status"] = "DRY_RUN"
                summary["rows"].append(row_info)
                continue

            try:
                before = identity.get_match_provider_mapping(match.id, "fotmob", production_only=False)
                before_snapshot = (
                    before.provider_match_id,
                    before.status,
                    float(before.confidence or 0),
                ) if before else None
                saved = identity.upsert_match_provider_id(
                    match_id=match.id,
                    provider="fotmob",
                    provider_match_id=str(candidate["provider_match_id"]),
                    provider_match_name=_candidate_name(candidate),
                    confidence=float(candidate.get("confidence") or 0),
                    status=status,
                    source=str(candidate.get("source") or "fotmob_search"),
                    force=(mode == "force_refresh"),
                )
                db.commit()
                after_snapshot = (
                    saved.provider_match_id,
                    saved.status,
                    float(saved.confidence or 0),
                )
                if status == "AUTO_VERIFIED":
                    if before_snapshot != after_snapshot:
                        summary["auto_verified_inserted_updated"] += 1
                elif status == "CANDIDATE":
                    if before_snapshot != after_snapshot:
                        summary["candidate_created"] += 1
                row_info["write_status"] = "WROTE"
            except Exception as exc:
                db.rollback()
                row_info["write_status"] = "ERROR"
                row_info["error"] = str(exc)
                summary["rejected"] += 1
            summary["rows"].append(row_info)

        if dry_run:
            db.rollback()
        return summary
    finally:
        if own_session:
            db.close()


def _print_summary(summary: dict[str, Any], top: int = 50) -> None:
    print("Backfill FotMob match IDs:")
    print(f"- scanned matches: {summary['scanned_matches']}")
    print(f"- AUTO_VERIFIED inserted/updated: {summary['auto_verified_inserted_updated']}")
    print(f"- MANUAL_APPROVED untouched: {summary['manual_approved_untouched']}")
    print(f"- CANDIDATE created: {summary['candidate_created']}")
    print(f"- REJECTED: {summary['rejected']}")
    print(f"- ambiguous: {summary['ambiguous']}")
    print(f"- missing: {summary['missing']}")
    print(f"- TEAM_MAPPING_REQUIRED: {summary['team_mapping_required']}")
    print("")
    print("Top results:")
    print("match_id | league | kickoff | home | away | candidate_fotmob_match_id | score | status | reason | write_status")
    for row in summary["rows"][:top]:
        print(
            f"{row.get('match_id')} | {row.get('league')} | {row.get('kickoff')} | "
            f"{row.get('home')} | {row.get('away')} | {row.get('candidate_fotmob_match_id')} | "
            f"{row.get('score')} | {row.get('status')} | {row.get('reason')} | {row.get('write_status')}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill FotMob match_provider_ids mappings")
    parser.add_argument("--international-only", action="store_true")
    parser.add_argument("--match-id")
    parser.add_argument("--league")
    parser.add_argument("--from-date")
    parser.add_argument("--to-date")
    parser.add_argument("--mode", choices=("missing_only", "force_refresh"), default="missing_only")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--write-candidates", action="store_true")
    args = parser.parse_args()
    init_db()
    summary = backfill_fotmob_match_ids(
        international_only=args.international_only,
        match_id=args.match_id,
        league=args.league,
        from_date=args.from_date,
        to_date=args.to_date,
        mode=args.mode,
        limit=args.limit,
        dry_run=args.dry_run,
        write_candidates=args.write_candidates,
    )
    _print_summary(summary)


if __name__ == "__main__":
    main()
