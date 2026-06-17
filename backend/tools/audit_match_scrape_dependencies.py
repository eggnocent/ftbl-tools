"""Audit whether matches have verified provider IDs needed for scraping."""

from __future__ import annotations

import argparse

from backend.models.database import Match, MatchProviderId, SessionLocal, TeamCanonical, TeamProviderId, init_db
from backend.services.match_identity_service import MatchIdentityService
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


def build_match_provider_audit(
    international_only: bool = False,
    top: int = 30,
    discover_candidates: bool = True,
) -> str:
    db = SessionLocal()
    try:
        match_identity = MatchIdentityService(db)
        provider_ids = _verified_provider_ids(db)
        matches = db.query(Match).order_by(Match.match_date.asc(), Match.id.asc()).all()
        if international_only:
            matches = [m for m in matches if is_international_match(m)]

        selected_match_ids = {str(match.id) for match in matches}
        verified_match_ids = {
            row.match_id
            for row in db.query(MatchProviderId).filter(
                MatchProviderId.provider == "fotmob",
                MatchProviderId.status.in_(VERIFIED_STATUSES),
            ).all()
            if row.match_id in selected_match_ids
        }
        candidate_rows = [
            row
            for row in db.query(MatchProviderId).filter(
                MatchProviderId.provider == "fotmob",
                MatchProviderId.status == "CANDIDATE",
            ).all()
            if row.match_id in selected_match_ids
        ]
        candidate_match_ids = {row.match_id for row in candidate_rows}

        team_ready = 0
        match_lineup_ready = 0
        match_provider_required = 0
        team_mapping_required = 0
        missing_rows: list[dict] = []
        candidate_rows_out: list[dict] = []

        for match in matches:
            deps = match_identity.prepare_fotmob_match_dependencies(match.id)
            if deps.get("status") != "READY":
                team_mapping_required += 1
                if len(missing_rows) < top:
                    missing_rows.append(_missing_row(match, deps, provider_ids, "TEAM_MAPPING_REQUIRED"))
                continue

            team_ready += 1
            if str(match.id) in verified_match_ids:
                match_lineup_ready += 1
                continue

            match_provider_required += 1
            if len(missing_rows) < top:
                reason = "CANDIDATE_ONLY_REJECTED" if str(match.id) in candidate_match_ids else "MATCH_PROVIDER_MAPPING_REQUIRED"
                missing_rows.append(_missing_row(match, deps, provider_ids, reason))

            if discover_candidates and len(candidate_rows_out) < top:
                for candidate in match_identity.find_fotmob_match_candidates(match.id):
                    if not candidate.get("provider_match_id"):
                        continue
                    candidate_rows_out.append({
                        "match_id": str(match.id),
                        "candidate_fotmob_match_id": candidate.get("provider_match_id"),
                        "score": candidate.get("confidence"),
                        "status": candidate.get("status"),
                        "reason": candidate.get("reason"),
                    })
                    if len(candidate_rows_out) >= top:
                        break

        live_ambiguous = {
            (row["match_id"], row["candidate_fotmob_match_id"])
            for row in candidate_rows_out
            if row.get("status") == "CANDIDATE"
        }
        ambiguous_count = len(candidate_rows) + len(live_ambiguous)

        lines = [
            f"international matches total: {len(matches)}",
            f"team-mapping READY: {team_ready}",
            f"fotmob_match_id mapped: {len(verified_match_ids)}",
            f"MATCH_LINEUP READY: {match_lineup_ready}",
            f"MATCH_PROVIDER_MAPPING_REQUIRED: {match_provider_required}",
            f"ambiguous candidates: {ambiguous_count}",
            f"missing fotmob_match_id: {match_provider_required}",
            f"TEAM_MAPPING_REQUIRED: {team_mapping_required}",
            "",
            "Top missing:",
            "match_id | league | kickoff | home | away | home_fotmob_team_id | away_fotmob_team_id | reason",
        ]
        for row in missing_rows[:top]:
            lines.append(
                f"{row['match_id']} | {row['league']} | {row['kickoff']} | {row['home']} | {row['away']} | "
                f"{row['home_fotmob_team_id']} | {row['away_fotmob_team_id']} | {row['reason']}"
            )
        lines.extend([
            "",
            "Top candidates:",
            "match_id | candidate_fotmob_match_id | score | status | reason",
        ])
        for row in candidate_rows_out[:top]:
            lines.append(
                f"{row['match_id']} | {row['candidate_fotmob_match_id']} | "
                f"{row['score']} | {row['status']} | {row['reason']}"
            )
        return "\n".join(lines)
    finally:
        db.close()


def _missing_row(match: Match, deps: dict, provider_ids: dict[int, dict[str, str]], reason: str) -> dict:
    home_cid = getattr(match, "home_canonical_team_id", None)
    away_cid = getattr(match, "away_canonical_team_id", None)
    return {
        "match_id": str(match.id),
        "league": match.league,
        "kickoff": match.match_date.isoformat() if match.match_date else None,
        "home": match.home_team,
        "away": match.away_team,
        "home_fotmob_team_id": (deps.get("home") or {}).get("fotmob_team_id") or provider_ids.get(home_cid, {}).get("fotmob"),
        "away_fotmob_team_id": (deps.get("away") or {}).get("fotmob_team_id") or provider_ids.get(away_cid, {}).get("fotmob"),
        "reason": reason if deps.get("status") == "READY" else ",".join(deps.get("missing", [])),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit match scrape dependency readiness")
    parser.add_argument("--international-only", action="store_true")
    parser.add_argument("--sample-limit", type=int, default=50)
    parser.add_argument("--missing-provider", choices=("espn", "fotmob", "whoscored"))
    parser.add_argument("--rank-by-impact", action="store_true")
    parser.add_argument("--top", type=int, default=50)
    parser.add_argument("--top-missing-whoscored", action="store_true")
    parser.add_argument("--include-match-provider", action="store_true")
    args = parser.parse_args()
    init_db()
    if args.include_match_provider:
        print(build_match_provider_audit(args.international_only, args.top, discover_candidates=args.rank_by_impact))
    elif args.top_missing_whoscored:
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
