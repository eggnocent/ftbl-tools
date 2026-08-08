"""Repair obvious Tier A match canonical IDs from verified context."""

from __future__ import annotations

import argparse
import json

from sqlalchemy import or_

from backend.models.database import Match, SessionLocal, init_db


FIXES: tuple[dict, ...] = (
    {
        "league": "La Liga",
        "team_name": "Athletic Club",
        "canonical_team_id": 375,
        "reason": "Athletic Club Spain canonical; avoids Athletic Club Brazil ambiguity",
    },
    {
        "league": "La Liga",
        "team_name": "Barcelona",
        "canonical_team_id": 418,
        "reason": "FC Barcelona canonical; avoids Barcelona SC Ecuador misattachment",
    },
)


def run(*, apply: bool = False) -> dict:
    init_db()
    db = SessionLocal()
    result = {"apply": apply, "updated": [], "total_refs": 0}
    try:
        for fix in FIXES:
            league = fix["league"]
            team_name = fix["team_name"]
            cid = int(fix["canonical_team_id"])
            home_rows = db.query(Match).filter(
                Match.league == league,
                Match.home_team == team_name,
                or_(Match.home_canonical_team_id.is_(None), Match.home_canonical_team_id != cid),
            ).all()
            away_rows = db.query(Match).filter(
                Match.league == league,
                Match.away_team == team_name,
                or_(Match.away_canonical_team_id.is_(None), Match.away_canonical_team_id != cid),
            ).all()
            payload = {
                **fix,
                "home_match_ids": [str(row.id) for row in home_rows],
                "away_match_ids": [str(row.id) for row in away_rows],
                "updated_refs": len(home_rows) + len(away_rows),
            }
            if apply:
                for row in home_rows:
                    row.home_canonical_team_id = cid
                for row in away_rows:
                    row.away_canonical_team_id = cid
            result["updated"].append(payload)
            result["total_refs"] += payload["updated_refs"]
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
    parser = argparse.ArgumentParser(description="Repair obvious Tier A match canonical IDs")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(apply=args.apply), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
