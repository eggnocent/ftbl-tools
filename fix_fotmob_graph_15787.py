#!/usr/bin/env python3
"""
One-shot: validate + persist FotMob match mapping, then run lineup/stats/manager
scrapes for match_id 15787 (England vs Croatia).

Rules:
  - No fuzzy auto-approve
  - Validation MUST confirm both local DB team names AND FotMob API team names match
  - Status = MANUAL_APPROVED only if validation passes
"""

import sys
import json
import requests

# Ensure project root is on path
import os
os.chdir("/home/egnooc/Documents/footballTools")
sys.path.insert(0, ".")

MATCH_ID = 15787
FOTMOB_MATCH_ID = "4667825"
FOTMOB_MATCH_URL = "https://www.fotmob.com/matches/england-vs-croatia/2viayw#4667825"
EXPECTED_HOME = "England"
EXPECTED_AWAY = "Croatia"

_SUGGEST_URL = "https://apigw.fotmob.com/searchapi/suggest"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0",
    "Origin": "https://www.fotmob.com",
}


def _normalize(name: str) -> str:
    return name.strip().casefold()


def validate_fotmob_match(fotmob_match_id: str, expected_home: str, expected_away: str) -> dict:
    """Hit the FotMob search suggest API, find match by ID, verify team names."""
    print(f"\n[validate] Querying FotMob suggest API for '{expected_home} {expected_away}'...")
    search_term = f"{expected_home} {expected_away}"
    try:
        r = requests.get(
            _SUGGEST_URL,
            params={"term": search_term, "lang": "en"},
            headers=_HEADERS,
            timeout=20,
        )
        r.raise_for_status()
        payload = r.json()
    except Exception as exc:
        return {"ok": False, "reason": f"HTTP_FAIL:{exc}"}

    for group in payload.get("matchSuggest") or []:
        for option in group.get("options") or []:
            raw = option.get("payload") or {}
            oid = str(raw.get("id") or "")
            if oid == fotmob_match_id:
                home_name = raw.get("homeName") or ""
                away_name = raw.get("awayName") or ""
                print(f"[validate] Found match ID {fotmob_match_id}: '{home_name}' vs '{away_name}'")
                # Accept if both team names match (case-insensitive, allow partial)
                from difflib import SequenceMatcher
                home_ok = (
                    _normalize(expected_home) in _normalize(home_name)
                    or _normalize(home_name) in _normalize(expected_home)
                    or SequenceMatcher(None, _normalize(expected_home), _normalize(home_name)).ratio() >= 0.80
                )
                away_ok = (
                    _normalize(expected_away) in _normalize(away_name)
                    or _normalize(away_name) in _normalize(expected_away)
                    or SequenceMatcher(None, _normalize(expected_away), _normalize(away_name)).ratio() >= 0.80
                )
                if home_ok and away_ok:
                    return {
                        "ok": True,
                        "fotmob_match_id": fotmob_match_id,
                        "home_name": home_name,
                        "away_name": away_name,
                        "match_date": raw.get("matchDate"),
                        "league": raw.get("leagueName"),
                        "match_name": f"{home_name} vs {away_name}",
                    }
                else:
                    return {
                        "ok": False,
                        "reason": f"TEAM_MISMATCH: found '{home_name}' vs '{away_name}', "
                                  f"expected '{expected_home}' vs '{expected_away}' "
                                  f"(home_ok={home_ok}, away_ok={away_ok})",
                    }

    # Not found via first search - try away-only
    print(f"[validate] Not found via '{search_term}', retrying with '{expected_away}'...")
    try:
        r2 = requests.get(
            _SUGGEST_URL,
            params={"term": expected_away, "lang": "en"},
            headers=_HEADERS,
            timeout=20,
        )
        r2.raise_for_status()
        payload2 = r2.json()
    except Exception as exc:
        return {"ok": False, "reason": f"HTTP_FAIL_RETRY:{exc}"}

    for group in payload2.get("matchSuggest") or []:
        for option in group.get("options") or []:
            raw = option.get("payload") or {}
            oid = str(raw.get("id") or "")
            if oid == fotmob_match_id:
                home_name = raw.get("homeName") or ""
                away_name = raw.get("awayName") or ""
                print(f"[validate] Found via retry: '{home_name}' vs '{away_name}'")
                from difflib import SequenceMatcher
                home_ok = SequenceMatcher(None, _normalize(expected_home), _normalize(home_name)).ratio() >= 0.80
                away_ok = SequenceMatcher(None, _normalize(expected_away), _normalize(away_name)).ratio() >= 0.80
                if home_ok and away_ok:
                    return {
                        "ok": True,
                        "fotmob_match_id": fotmob_match_id,
                        "home_name": home_name,
                        "away_name": away_name,
                        "match_date": raw.get("matchDate"),
                        "league": raw.get("leagueName"),
                        "match_name": f"{home_name} vs {away_name}",
                    }
                else:
                    return {
                        "ok": False,
                        "reason": f"TEAM_MISMATCH_RETRY: '{home_name}' vs '{away_name}'",
                    }

    return {"ok": False, "reason": f"MATCH_ID_{fotmob_match_id}_NOT_FOUND_IN_SUGGEST_API"}


def main():
    from backend.models.database import Match, SessionLocal
    from backend.services.match_identity_service import MatchIdentityService
    from backend.services.fotmob_lineup_service import scrape_lineup_for_match
    from backend.services.fotmob_player_stats_service import scrape_player_stats_for_match
    from backend.services.fotmob_manager_profile_service import scrape_manager_context_for_match

    db = SessionLocal()
    try:
        # ── Step 0: Confirm local DB match ──────────────────────────────────────
        print(f"\n{'='*60}")
        print(f"Step 0: Verify local DB match {MATCH_ID}")
        match = db.query(Match).filter(Match.id == MATCH_ID).first()
        if not match:
            print(f"ERROR: match_id {MATCH_ID} not found in DB.")
            sys.exit(1)
        print(f"  DB fixture: '{match.home_team}' vs '{match.away_team}'")
        if _normalize(match.home_team) != _normalize(EXPECTED_HOME):
            print(f"ERROR: home_team mismatch: DB='{match.home_team}', expected='{EXPECTED_HOME}'")
            sys.exit(1)
        if _normalize(match.away_team) != _normalize(EXPECTED_AWAY):
            print(f"ERROR: away_team mismatch: DB='{match.away_team}', expected='{EXPECTED_AWAY}'")
            sys.exit(1)
        print(f"  ✓ Local DB confirmed: {match.home_team} vs {match.away_team}")

        # ── Step 1: Validate FotMob match ───────────────────────────────────────
        print(f"\n{'='*60}")
        print(f"Step 1: Validate FotMob match ID {FOTMOB_MATCH_ID}")
        validation = validate_fotmob_match(FOTMOB_MATCH_ID, EXPECTED_HOME, EXPECTED_AWAY)
        print(f"  Validation result: {json.dumps(validation, indent=2)}")
        if not validation.get("ok"):
            print(f"ERROR: FotMob validation failed — {validation.get('reason')}")
            print("Aborting: cannot persist without confirmed match identity.")
            sys.exit(1)
        print(f"  ✓ FotMob confirmed: {validation['match_name']} ({validation.get('league')})")

        # ── Step 2: Persist mapping ──────────────────────────────────────────────
        print(f"\n{'='*60}")
        print(f"Step 2: Persist FotMob match provider mapping")
        svc = MatchIdentityService(db)
        provider_match_name = validation["match_name"]
        result = svc.upsert_match_provider_id(
            match_id=MATCH_ID,
            provider="fotmob",
            provider_match_id=FOTMOB_MATCH_ID,
            provider_match_name=provider_match_name,
            provider_match_url=FOTMOB_MATCH_URL,
            confidence=1.0,
            status="MANUAL_APPROVED",
            source="manual_task_fix_15787",
            force=False,
            allow_manual_overwrite=False,
        )
        db.commit()
        print(f"  ✓ Mapping persisted: {result.provider} / {result.provider_match_id} / {result.status}")

        # ── Step 3: Scrape lineup ────────────────────────────────────────────────
        print(f"\n{'='*60}")
        print(f"Step 3: Scrape FotMob lineup for match {MATCH_ID}")
        lineup_result = scrape_lineup_for_match(db, MATCH_ID, mode="missing_only")
        print(f"  Status: {lineup_result.get('status')}")
        print(f"  Players found: {lineup_result.get('players_found')}")
        print(f"  Starters: {lineup_result.get('starters_found')}")
        print(f"  Substitutes: {lineup_result.get('substitutes_found')}")
        if lineup_result.get("warnings"):
            print(f"  Warnings: {lineup_result['warnings']}")
        if lineup_result.get("status") in ("FAILED", "MATCH_PROVIDER_MAPPING_REQUIRED", "TEAM_MAPPING_REQUIRED"):
            print(f"ERROR: Lineup scrape failed: {lineup_result.get('status')} / {lineup_result.get('error') or lineup_result.get('missing')}")
            sys.exit(1)

        # ── Step 4: Scrape player stats ─────────────────────────────────────────
        print(f"\n{'='*60}")
        print(f"Step 4: Scrape FotMob player stats for match {MATCH_ID}")
        stats_result = scrape_player_stats_for_match(db, MATCH_ID, mode="missing_only")
        print(f"  Status: {stats_result.get('status')}")
        print(f"  Player stats rows inserted: {stats_result.get('player_stats_rows_inserted')}")
        print(f"  Players with rating: {stats_result.get('players_with_rating')}")
        if stats_result.get("warnings"):
            print(f"  Warnings: {stats_result['warnings']}")
        if stats_result.get("status") == "FAILED":
            print(f"  WARNING: Player stats scrape failed: {stats_result.get('error')}")
            print("  Continuing to manager context anyway...")

        # ── Step 5: Scrape manager context ──────────────────────────────────────
        print(f"\n{'='*60}")
        print(f"Step 5: Scrape manager context for match {MATCH_ID}")
        mgr_result = scrape_manager_context_for_match(db, MATCH_ID, mode="missing_only")
        print(f"  Status: {mgr_result.get('status')}")
        if isinstance(mgr_result.get("assignments"), list):
            for asgn in mgr_result["assignments"]:
                print(f"  [{asgn.get('side')}] {asgn.get('manager_name')} (profile: {asgn.get('profile_status')})")
        if mgr_result.get("warnings"):
            print(f"  Warnings: {mgr_result['warnings']}")

        print(f"\n{'='*60}")
        print("All steps complete.")
        print("Run: venv/bin/python -m backend.tools.audit_match_graph_integrity --match-id 15787")

    finally:
        db.close()


if __name__ == "__main__":
    main()
