"""Fix obvious Tier A canonical identity splits.

This is intentionally small and explicit.  It only handles pairs found during
the Tier A audit where two canonical rows are the same club, but provider IDs
are split across them.  Ambiguous cases (e.g. Nacional across countries, York
City vs New York City) are left untouched.
"""

from __future__ import annotations

import argparse
import json

from sqlalchemy import or_

from backend.models.database import (
    SessionLocal,
    TeamCanonical,
    TeamProviderId,
    TeamStats,
    init_db,
)
from backend.services.team_identity_merge import merge_canonical_entities


# survivor_id, loser_id, reason
_LEGACY_MERGE_PAIRS: tuple[tuple[int, int, str], ...] = (
    (276, 1445, "AC Milan <- Milan FotMob-only duplicate"),
    (1579, 1180, "AS Roma <- Roma provider duplicate"),
    (1578, 833, "Internazionale <- Inter provider duplicate"),
    (1582, 745, "SC Freiburg <- Freiburg provider duplicate"),
    (1602, 2233, "SV 07 Elversberg <- SV Elversberg duplicate"),
    (1452, 1041, "1. FC Nürnberg <- Nuernberg WhoScored duplicate"),
    (1450, 814, "Hertha BSC <- Hertha Berlin duplicate"),
    (1601, 1454, "SpVgg Greuther Fürth <- Greuther Fürth FotMob duplicate"),
    (1601, 785, "SpVgg Greuther Fürth <- Greuther Fuerth WhoScored duplicate"),
    (1584, 1171, "Stade Rennais <- Rennes FotMob duplicate"),
    (730, 1624, "Feyenoord <- Feyenoord Rotterdam duplicate"),
    (1459, 1633, "Cercle Brugge <- Cercle Brugge KSV duplicate"),
    (1630, 760, "Racing Genk <- Genk provider duplicate"),
    (1627, 1258, "Royal Charleroi SC <- Sporting Charleroi provider duplicate"),
    (846, 1456, "Istanbul Basaksehir <- Başakşehir FotMob duplicate"),
    (1707, 886, "Krylia Sovetov <- Krylya Sovetov Samara WhoScored duplicate"),
    (1547, 926, "LAFC <- Los Angeles FC WhoScored duplicate"),
    (418, 2430, "Barcelona <- FC Barcelona duplicate"),
    (1402, 1377, "Wolverhampton Wanderers <- Wolves WhoScored duplicate"),
    (1706, 713, "Akhmat Grozny <- FK Akhmat WhoScored duplicate"),
    (1634, 808, "Heart of Midlothian <- Hearts WhoScored duplicate"),
    (1862, 378, "Athletico-PR <- Athletico Paranaense WhoScored duplicate"),
)


WHOSCORED_TEAM_STATS_MERGE_PAIRS: tuple[tuple[int, int, str], ...] = (
    (1586, 899, "Le Havre AC <- Le Havre legacy identity"),
    (1587, 400, "AJ Auxerre <- Auxerre legacy identity"),
    (1031, 2362, "Nizhny Novgorod <- Pari Nizhny Novgorod duplicate"),
    (1627, 2343, "Royal Charleroi SC <- RC Sporting Charleroi duplicate"),
)


MERGE_PAIRS = _LEGACY_MERGE_PAIRS + WHOSCORED_TEAM_STATS_MERGE_PAIRS


# provider, provider_team_id, canonical_team_id, target_status, reason
PROMOTE_PROVIDER_ROWS: tuple[tuple[str, str, int, str, str], ...] = (
    ("fotmob", "8650", 920, "AUTO_VERIFIED", "Liverpool FotMob ID exact alias candidate"),
    ("fotmob", "8315", 375, "AUTO_VERIFIED", "Athletic Club Spain FotMob ID from La Liga fixture context"),
    ("fotmob", "8634", 418, "AUTO_VERIFIED", "FC Barcelona FotMob ID from La Liga fixture context"),
    ("espn", "93", 375, "AUTO_VERIFIED", "Athletic Club Spain ESPN ID from La Liga fixture context"),
    ("espn", "name:Athletic Club", 375, "AUTO_VERIFIED", "Athletic Club Spain ESPN name from La Liga fixture context"),
)


# provider, provider_team_id, canonical_team_id, provider_team_name, reason
UPSERT_PROVIDER_ROWS: tuple[tuple[str, str, int, str, str], ...] = (
    ("fotmob", "8398", 2218, "Energie Cottbus", "Tier A FotMob fixture exact team ID"),
    ("fotmob", "6413", 1068, "PEC Zwolle", "Tier A FotMob fixture exact team ID"),
    ("fotmob", "1786", 2220, "Academico Viseu", "Tier A FotMob fixture exact team ID"),
    ("fotmob", "10214", 1618, "Nacional", "Tier A Primeira Liga fixture ID; replaces ambiguous candidate"),
    ("fotmob", "6702", 2222, "Lommel", "Tier A FotMob fixture team ID"),
    ("fotmob", "8475", 2223, "SK Beveren", "Tier A FotMob fixture team ID for Waasland-Beveren"),
    ("fotmob", "96498", 2488, "Amed Sportif", "Tier A FotMob fixture team ID for Amed SFK"),
    ("fotmob", "281467", 2489, "Erzurumspor FK", "Tier A FotMob fixture team ID for Erzurum BB"),
    ("fotmob", "357274", 2251, "Çorum FK", "Tier A FotMob fixture exact team ID"),
    ("whoscored", "202", 2186, "Rochdale", "Tier A WhoScored 2026-2027 league page team ID"),
    ("whoscored", "100", 2187, "York", "Tier A WhoScored 2026-2027 league page team ID for York City"),
    ("whoscored", "286", 2218, "Energie Cottbus", "Tier A WhoScored 2026-2027 league page team ID"),
    ("whoscored", "757", 2217, "Osnabrueck", "Tier A WhoScored 2026-2027 league page team ID for VfL Osnabruck"),
    ("whoscored", "1440", 2220, "Academico Viseu", "Tier A WhoScored 2026-2027 league page team ID"),
    ("whoscored", "264", 2219, "Maritimo", "Tier A WhoScored 2026-2027 league page team ID"),
    ("whoscored", "886", 2221, "Kortrijk", "Tier A WhoScored 2026-2027 league page team ID for KV Kortrijk"),
    ("whoscored", "236", 2222, "Lommel", "Tier A WhoScored 2026-2027 league page team ID for Lommel SK"),
    ("whoscored", "2646", 2223, "SK Beveren", "Tier A WhoScored 2026-2027 league page team ID for Waasland-Beveren"),
    ("whoscored", "4950", 2488, "Amed Sportif", "Tier A WhoScored 2026-2027 league page team ID for Amed SFK"),
    ("whoscored", "10533", 2489, "Erzurumspor FK", "Tier A WhoScored 2026-2027 league page team ID for Erzurum BB"),
    ("whoscored", "11933", 2251, "Corum FK", "Tier A WhoScored 2026-2027 league page team ID for Çorum FK"),
    ("whoscored", "1001", 2198, "Fakel", "Tier A WhoScored 2026-2027 league page team ID for Fakel Voronezh"),
    ("whoscored", "28576", 2199, "Rodina", "Tier A WhoScored 2026-2027 league page team ID for Rodina Moscow"),
)


# provider, provider_team_id, canonical_team_id, provider_team_name, reason
FORCE_REASSIGN_PROVIDER_ROWS: tuple[tuple[str, str, int, str, str], ...] = (
    ("espn", "83", 418, "Barcelona", "ESPN team id 83 is FC Barcelona; was incorrectly attached to Barcelona SC"),
)


# league, TeamStats.team_name, canonical_team_id, reason
#
# These are cross-club false attachments, not duplicate canonical entities, so
# merging would be destructive (Barcelona SC and FC Barcelona are real, separate
# clubs).  Repair only the scoped legacy references.
TEAM_STATS_CANONICAL_FIXES: tuple[tuple[str, str, int, str], ...] = (
    ("La Liga", "Barcelona", 418,
     "La Liga Barcelona is FC Barcelona; never Barcelona SC Ecuador"),
)


def _team_label(db, canonical_id: int) -> str:
    team = db.query(TeamCanonical).filter(TeamCanonical.id == int(canonical_id)).first()
    if not team:
        return f"{canonical_id}:<missing>"
    return f"{team.id}:{team.canonical_name} [{team.status}]"


def run(*, apply: bool = False, whoscored_stats_only: bool = False) -> dict:
    init_db()
    db = SessionLocal()
    result = {
        "apply": apply,
        "whoscored_stats_only": whoscored_stats_only,
        "promoted": [],
        "promotion_skipped": [],
        "upserted": [],
        "upsert_skipped": [],
        "force_reassigned": [],
        "force_reassign_skipped": [],
        "team_stats_fixed": [],
        "team_stats_fix_skipped": [],
        "merged": [],
        "merge_skipped": [],
        "stats": {"aliases": 0, "providers": 0, "refs": 0, "team_stats_fixed": 0},
    }
    try:
        promote_rows = () if whoscored_stats_only else PROMOTE_PROVIDER_ROWS
        provider_upserts = () if whoscored_stats_only else UPSERT_PROVIDER_ROWS
        provider_reassignments = () if whoscored_stats_only else FORCE_REASSIGN_PROVIDER_ROWS
        merge_pairs = (
            WHOSCORED_TEAM_STATS_MERGE_PAIRS
            if whoscored_stats_only
            else MERGE_PAIRS
        )

        for provider, provider_id, canonical_id, status, reason in promote_rows:
            row = db.query(TeamProviderId).filter(
                TeamProviderId.provider == provider,
                TeamProviderId.provider_team_id == str(provider_id),
            ).first()
            payload = {
                "provider": provider,
                "provider_team_id": str(provider_id),
                "canonical_team_id": int(canonical_id),
                "status": status,
                "reason": reason,
            }
            if row is None:
                result["promotion_skipped"].append({**payload, "skip_reason": "provider_row_missing"})
                continue
            if int(row.canonical_team_id) != int(canonical_id):
                result["promotion_skipped"].append({
                    **payload,
                    "skip_reason": "provider_row_owned_by_other_canonical",
                    "owner": int(row.canonical_team_id),
                })
                continue
            payload["old_status"] = row.status
            if apply:
                row.status = status
                row.source = f"tier_a_identity_fix:{reason}"
            result["promoted"].append(payload)

        for provider, provider_id, canonical_id, provider_name, reason in provider_reassignments:
            row = db.query(TeamProviderId).filter(
                TeamProviderId.provider == provider,
                TeamProviderId.provider_team_id == str(provider_id),
            ).first()
            payload = {
                "provider": provider,
                "provider_team_id": str(provider_id),
                "canonical_team_id": int(canonical_id),
                "provider_team_name": provider_name,
                "reason": reason,
            }
            if row is None:
                result["force_reassign_skipped"].append({**payload, "skip_reason": "provider_row_missing"})
                continue
            payload["old_owner"] = int(row.canonical_team_id)
            payload["old_status"] = row.status
            if apply:
                row.canonical_team_id = int(canonical_id)
                row.provider_team_name = provider_name
                row.status = "AUTO_VERIFIED"
                row.confidence = 1.0
                row.source = f"tier_a_identity_fix:{reason}"
            result["force_reassigned"].append(payload)

        for provider, provider_id, canonical_id, provider_name, reason in provider_upserts:
            row = db.query(TeamProviderId).filter(
                TeamProviderId.provider == provider,
                TeamProviderId.provider_team_id == str(provider_id),
            ).first()
            payload = {
                "provider": provider,
                "provider_team_id": str(provider_id),
                "canonical_team_id": int(canonical_id),
                "provider_team_name": provider_name,
                "reason": reason,
            }
            if row is not None:
                payload["old_owner"] = int(row.canonical_team_id)
                payload["old_status"] = row.status
                # Only reassign non-production candidate rows.  Verified rows are
                # controlled by explicit merges above, not silent reassignment.
                if row.status in {"AUTO_VERIFIED", "MANUAL_APPROVED"} and int(row.canonical_team_id) != int(canonical_id):
                    result["upsert_skipped"].append({**payload, "skip_reason": "verified_owner_conflict"})
                    continue
                if apply:
                    row.canonical_team_id = int(canonical_id)
                    row.provider_team_name = provider_name
                    row.status = "AUTO_VERIFIED"
                    row.confidence = 1.0
                    row.source = f"tier_a_identity_fix:{reason}"
                result["upserted"].append(payload)
                continue
            if apply:
                db.add(TeamProviderId(
                    canonical_team_id=int(canonical_id),
                    provider=provider,
                    provider_team_id=str(provider_id),
                    provider_team_name=provider_name,
                    status="AUTO_VERIFIED",
                    confidence=1.0,
                    source=f"tier_a_identity_fix:{reason}",
                ))
            result["upserted"].append(payload)

        for league, team_name, canonical_id, reason in TEAM_STATS_CANONICAL_FIXES:
            target = db.query(TeamCanonical).filter(
                TeamCanonical.id == int(canonical_id),
                TeamCanonical.status != "MERGED",
            ).first()
            payload = {
                "league": league,
                "team_name": team_name,
                "canonical_team_id": int(canonical_id),
                "reason": reason,
            }
            if target is None:
                result["team_stats_fix_skipped"].append({
                    **payload,
                    "skip_reason": "canonical_target_missing_or_merged",
                })
                continue
            rows = db.query(TeamStats).filter(
                TeamStats.league == league,
                TeamStats.team_name == team_name,
                or_(
                    TeamStats.canonical_team_id.is_(None),
                    TeamStats.canonical_team_id != int(canonical_id),
                ),
            ).all()
            payload["row_ids"] = [int(row.id) for row in rows]
            payload["old_canonical_team_ids"] = sorted({
                int(row.canonical_team_id)
                for row in rows
                if row.canonical_team_id is not None
            })
            if apply:
                for row in rows:
                    row.canonical_team_id = int(canonical_id)
            result["team_stats_fixed"].append(payload)
            result["stats"]["team_stats_fixed"] += len(rows)

        for survivor_id, loser_id, reason in merge_pairs:
            survivor = db.query(TeamCanonical).filter(TeamCanonical.id == survivor_id).first()
            loser = db.query(TeamCanonical).filter(TeamCanonical.id == loser_id).first()
            payload = {
                "survivor": _team_label(db, survivor_id),
                "loser": _team_label(db, loser_id),
                "reason": reason,
            }
            if survivor is None or loser is None:
                result["merge_skipped"].append({**payload, "skip_reason": "team_missing"})
                continue
            if loser.status == "MERGED":
                result["merge_skipped"].append({**payload, "skip_reason": "already_merged"})
                continue
            if apply:
                stat = merge_canonical_entities(db, survivor_id, loser_id)
            else:
                stat = {"aliases": None, "providers": None, "refs": None, "skipped": False}
            payload["merge_result"] = stat
            result["merged"].append(payload)
            if apply and not stat.get("skipped"):
                for key in ("aliases", "providers", "refs"):
                    result["stats"][key] += int(stat.get(key) or 0)

        if apply:
            db.commit()
        else:
            db.rollback()
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Fix obvious Tier A identity alias splits")
    parser.add_argument("--apply", action="store_true", help="Write changes; default is dry-run")
    parser.add_argument(
        "--whoscored-stats-only",
        action="store_true",
        help="Apply only the WhoScored TeamStats identity reconciliation",
    )
    args = parser.parse_args()
    print(json.dumps(
        run(apply=args.apply, whoscored_stats_only=args.whoscored_stats_only),
        indent=2,
        ensure_ascii=False,
    ))


if __name__ == "__main__":
    main()
