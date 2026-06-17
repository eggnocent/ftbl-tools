"""Audit whether matches have verified provider IDs needed for scraping."""

from __future__ import annotations

import argparse

from backend.models.database import Match, SessionLocal, TeamCanonical, TeamProviderId, init_db
from backend.services.team_identity_service import VERIFIED_STATUSES
from backend.tools.backfill_team_identity_from_espn_matches import is_international_match


def _provider_statuses(db) -> dict[int, dict[str, set[str]]]:
    out: dict[int, dict[str, set[str]]] = {}
    for row in db.query(TeamProviderId).all():
        out.setdefault(row.canonical_team_id, {}).setdefault(row.provider, set()).add(row.status)
    return out


def _verified_provider_ids(db) -> dict[int, dict[str, str]]:
    out: dict[int, dict[str, str]] = {}
    for row in db.query(TeamProviderId).filter(TeamProviderId.status.in_(VERIFIED_STATUSES)).all():
        out.setdefault(row.canonical_team_id, {}).setdefault(row.provider, row.provider_team_id)
    return out


def build_missing_provider_impact(
    *,
    provider: str,
    international_only: bool = False,
    top: int = 50,
) -> str:
    db = SessionLocal()
    try:
        provider_status = _provider_statuses(db)
        provider_ids = _verified_provider_ids(db)
        matches = db.query(Match).all()
        if international_only:
            matches = [m for m in matches if is_international_match(m)]

        impact: dict[int, dict] = {}
        for match in matches:
            for side in ("home", "away"):
                cid = getattr(match, f"{side}_canonical_team_id")
                if not cid:
                    continue
                statuses = provider_status.get(cid, {}).get(provider, set())
                if statuses & VERIFIED_STATUSES:
                    continue
                item = impact.setdefault(cid, {
                    "count": 0,
                    "leagues": [],
                    "matches": [],
                })
                item["count"] += 1
                if match.league not in item["leagues"] and len(item["leagues"]) < 3:
                    item["leagues"].append(match.league)
                if len(item["matches"]) < 3:
                    item["matches"].append(f"{match.id}:{match.home_team} vs {match.away_team}")

        ranked = []
        for cid, info in impact.items():
            team = db.query(TeamCanonical).filter(TeamCanonical.id == cid).first()
            if not team:
                continue
            ids = provider_ids.get(cid, {})
            ranked.append((
                info["count"],
                bool(ids.get("espn")),
                bool(ids.get("whoscored")),
                bool(ids.get("fotmob")),
                team.canonical_name,
                cid,
                info,
                ids,
            ))
        ranked.sort(key=lambda x: (-x[0], not (x[1] and x[2]), x[4]))

        lines = [
            "canonical_team_id | canonical_name | missing_match_count | has_espn | "
            "has_whoscored | has_fotmob | sample_leagues | sample_matches"
        ]
        for count, has_espn, has_ws, has_fm, name, cid, info, _ids in ranked[:top]:
            lines.append(
                f"{cid} | {name} | {count} | {has_espn} | {has_ws} | {has_fm} | "
                f"{'; '.join(info['leagues'])} | {'; '.join(info['matches'])}"
            )
        return "\n".join(lines)
    finally:
        db.close()


def build_missing_whoscored_impact(international_only: bool = False, top: int = 20) -> str:
    db = SessionLocal()
    try:
        provider_status = _provider_statuses(db)
        provider_ids = _verified_provider_ids(db)
        matches = db.query(Match).all()
        if international_only:
            matches = [m for m in matches if is_international_match(m)]
        impact: dict[int, int] = {}
        for match in matches:
            for side in ("home", "away"):
                cid = getattr(match, f"{side}_canonical_team_id")
                if not cid:
                    continue
                if provider_status.get(cid, {}).get("whoscored", set()) & VERIFIED_STATUSES:
                    continue
                impact[cid] = impact.get(cid, 0) + 1
        rows = []
        for cid, count in impact.items():
            team = db.query(TeamCanonical).filter(TeamCanonical.id == cid).first()
            if not team:
                continue
            ids = provider_ids.get(cid, {})
            rows.append((count, team.canonical_name, cid, bool(ids.get("espn")), bool(ids.get("fotmob"))))
        rows.sort(key=lambda x: (-x[0], x[1]))
        lines = ["canonical_team_id | canonical_name | missing_match_count | has_espn | has_fotmob | reason"]
        for count, name, cid, has_espn, has_fotmob in rows[:top]:
            lines.append(f"{cid} | {name} | {count} | {has_espn} | {has_fotmob} | missing_whoscored_provider")
        return "\n".join(lines)
    finally:
        db.close()


def build_missing_impact_report(international_only: bool = False, top: int = 30) -> str:
    db = SessionLocal()
    try:
        provider_status = _provider_statuses(db)
        provider_ids = _verified_provider_ids(db)
        matches = db.query(Match).all()
        if international_only:
            matches = [m for m in matches if is_international_match(m)]

        impact: dict[tuple[int, str], dict] = {}
        for match in matches:
            for side in ("home", "away"):
                cid = getattr(match, f"{side}_canonical_team_id")
                if not cid:
                    continue
                by_provider = provider_status.get(cid, {})
                for provider in ("espn", "fotmob", "whoscored"):
                    statuses = by_provider.get(provider, set())
                    if statuses & VERIFIED_STATUSES:
                        continue
                    item = impact.setdefault((cid, provider), {"count": 0, "matches": []})
                    item["count"] += 1
                    if len(item["matches"]) < 3:
                        item["matches"].append(f"{match.id}:{match.home_team} vs {match.away_team}")

        rows = []
        for (cid, provider), info in impact.items():
            team = db.query(TeamCanonical).filter(TeamCanonical.id == cid).first()
            if not team:
                continue
            ids = provider_ids.get(cid, {})
            rows.append((
                info["count"],
                team.canonical_name,
                provider,
                bool(ids.get("espn")),
                bool(ids.get("fotmob")),
                bool(ids.get("whoscored")),
                info["matches"],
            ))
        rows.sort(key=lambda x: (-x[0], x[2], x[1]))

        lines = [
            "team | missing_match_count | missing_provider | has_espn | "
            "has_fotmob | has_whoscored | sample_matches"
        ]
        for count, name, provider, has_espn, has_fotmob, has_ws, samples in rows[:top]:
            lines.append(
                f"{name} | {count} | {provider} | {has_espn} | {has_fotmob} | "
                f"{has_ws} | {'; '.join(samples)}"
            )
        return "\n".join(lines)
    finally:
        db.close()


def build_audit(international_only: bool = False, sample_limit: int = 50) -> str:
    db = SessionLocal()
    try:
        provider_status = _provider_statuses(db)
        matches = db.query(Match).all()
        if international_only:
            matches = [m for m in matches if is_international_match(m)]

        ready = 0
        required = 0
        missing_espn_canonical = 0
        missing_fotmob = 0
        missing_whoscored = 0
        candidate_rejected = 0
        samples: list[str] = []

        for match in matches:
            missing: list[str] = []
            for side in ("home", "away"):
                cid = getattr(match, f"{side}_canonical_team_id")
                if not cid:
                    missing.append(f"{side}.canonical_team_id")
                    missing_espn_canonical += 1
                    continue
                by_provider = provider_status.get(cid, {})
                for provider in ("espn", "fotmob", "whoscored"):
                    statuses = by_provider.get(provider, set())
                    if not (statuses & VERIFIED_STATUSES):
                        missing.append(f"{side}.{provider}_team_id")
                        if "CANDIDATE" in statuses:
                            candidate_rejected += 1
                        if provider == "fotmob":
                            missing_fotmob += 1
                        elif provider == "whoscored":
                            missing_whoscored += 1
                        elif provider == "espn":
                            missing_espn_canonical += 1
            if missing:
                required += 1
                if len(samples) < sample_limit:
                    samples.append(
                        f"{match.id} | {match.league} | {match.home_team} | {match.away_team} | "
                        f"{','.join(missing)}"
                    )
            else:
                ready += 1

        lines = [
            f"international matches total: {len(matches)}",
            f"READY: {ready}",
            f"TEAM_MAPPING_REQUIRED: {required}",
            f"missing ESPN canonical: {missing_espn_canonical}",
            f"missing FotMob provider: {missing_fotmob}",
            f"missing WhoScored provider: {missing_whoscored}",
            f"candidate-only rejected: {candidate_rejected}",
            "",
            "sample not ready:",
            "match_id | league | home | away | missing",
        ]
        lines.extend(samples)
        return "\n".join(lines)
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit match scrape dependency readiness")
    parser.add_argument("--international-only", action="store_true")
    parser.add_argument("--sample-limit", type=int, default=50)
    parser.add_argument("--missing-provider", choices=("espn", "fotmob", "whoscored"))
    parser.add_argument("--rank-by-impact", action="store_true")
    parser.add_argument("--top", type=int, default=50)
    parser.add_argument("--top-missing-whoscored", action="store_true")
    args = parser.parse_args()
    init_db()
    if args.top_missing_whoscored:
        print(build_missing_whoscored_impact(args.international_only, args.top))
    elif args.missing_provider and args.rank_by_impact:
        print(build_missing_provider_impact(
            provider=args.missing_provider,
            international_only=args.international_only,
            top=args.top,
        ))
    elif args.rank_by_impact:
        print(build_missing_impact_report(args.international_only, args.top))
    else:
        print(build_audit(args.international_only, args.sample_limit))


if __name__ == "__main__":
    main()
