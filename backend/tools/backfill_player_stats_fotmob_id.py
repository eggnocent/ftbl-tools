"""
Backfill PlayerStats.fotmob_player_id from FotMobMatchLineupPlayer.

Trust hierarchy:
  TRUSTED  — exact name match (case-insensitive) + unambiguous PlayerStats candidate
  CANDIDATE — name match but ambiguous (multiple clubs, no clear winner) — logged, NOT committed

Disambiguation for NT matches (multi-club players):
  1. Prefer club stats (non-NT league) over NT stats — more samples, better for prediction
  2. If unique non-NT club → TRUSTED (club_preferred)
  3. If multiple club entries → pick by highest apps (club_most_apps)
     unless top-2 tied within 3 apps → CANDIDATE (ambiguous_club_multi)
  4. If only NT stats → TRUSTED (nt_only)

Run:
  venv/bin/python -m backend.tools.backfill_player_stats_fotmob_id --dry-run
  venv/bin/python -m backend.tools.backfill_player_stats_fotmob_id --commit [--limit N]
"""
from __future__ import annotations

import argparse
import logging
from collections import defaultdict
from difflib import SequenceMatcher

logger = logging.getLogger(__name__)


def _norm(s: str | None) -> str:
    return (s or "").lower().strip()


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def _is_nt_league(league: str | None, nt_leagues: frozenset[str]) -> bool:
    if not league:
        return False
    return league in nt_leagues


def _apps(ps) -> int:
    """Appearances from PlayerStats — column is 'appearances', not 'apps'."""
    return getattr(ps, "appearances", None) or 0


def _disambiguate(
    ps_matches: list,
    nt_leagues: frozenset[str],
    apps_tie_margin: int = 3,
) -> tuple[object | None, str]:
    """Choose one PlayerStats row from multiple candidates.

    Returns (row | None, reason_tag).
    """
    club = [ps for ps in ps_matches if not _is_nt_league(ps.league, nt_leagues)]
    nt = [ps for ps in ps_matches if _is_nt_league(ps.league, nt_leagues)]

    if len(club) == 0:
        # Only NT stats — acceptable fallback
        if len(nt) == 1:
            return nt[0], "nt_only"
        # Multiple NT rows (different competitions) — take highest appearances
        nt_sorted = sorted(nt, key=_apps, reverse=True)
        if len(nt_sorted) >= 2:
            a1 = _apps(nt_sorted[0])
            a2 = _apps(nt_sorted[1])
            if a1 - a2 >= apps_tie_margin:
                return nt_sorted[0], "nt_most_apps"
        return None, "ambiguous_nt_multi"

    if len(club) == 1:
        return club[0], "club_preferred"

    # Multiple club entries: pick by most appearances in primary domestic league.
    # Exclude domestic cups AND European/continental cups.
    _NON_DOMESTIC = {
        "cup", "copa", "coupe", "pokal", "coppa", "fa ", "league cup",
        "champions", "europa", "conference", "continental", "super cup",
        "supercopa", "supercoupe",
    }
    main_club = [
        ps for ps in club
        if not any(kw in (ps.league or "").lower() for kw in _NON_DOMESTIC)
    ]
    candidates = main_club if main_club else club
    candidates_sorted = sorted(candidates, key=_apps, reverse=True)

    if len(candidates_sorted) == 1:
        return candidates_sorted[0], "club_preferred_no_cup"

    a1 = _apps(candidates_sorted[0])
    a2 = _apps(candidates_sorted[1])
    if a1 - a2 >= apps_tie_margin:
        return candidates_sorted[0], "club_most_apps"

    return None, "ambiguous_club_multi"


def run_backfill(
    db,
    dry_run: bool = True,
    limit: int | None = None,
    apps_tie_margin: int = 3,
) -> dict:
    """Backfill PlayerStats.fotmob_player_id using FotMobMatchLineupPlayer.

    Args:
        dry_run:        If True, no DB writes (default).
        limit:          Process at most this many PlayerStats rows.
        apps_tie_margin: Minimum apps gap to break a tie between club entries.
    """
    from sqlalchemy import case as sa_case
    from backend.models.database import (
        FotMobMatchLineupPlayer, PlayerStats, Match,
    )
    from backend.scraper.espn import NT_COMPETITIONS

    nt_leagues: frozenset[str] = frozenset(NT_COMPETITIONS)

    results = {
        "trusted_backfilled": 0,
        "already_had_id": 0,
        "candidate_only": 0,
        "no_match": 0,
        "errors": 0,
        "dry_run": dry_run,
    }

    # ── 1. Build player-id → (player_name, team_name) from FotMobMatchLineupPlayer + Match
    lp_rows = (
        db.query(
            FotMobMatchLineupPlayer.fotmob_player_id,
            FotMobMatchLineupPlayer.player_name,
            FotMobMatchLineupPlayer.side,
            Match.home_team,
            Match.away_team,
        )
        .join(Match, FotMobMatchLineupPlayer.match_id == Match.id)
        .filter(FotMobMatchLineupPlayer.fotmob_player_id.isnot(None))
        .all()
    )

    # Deduplicate: one canonical (name, team) per fotmob_player_id
    lp_by_id: dict[str, tuple[str, str]] = {}
    for fid, pname, side, home, away in lp_rows:
        if fid and fid not in lp_by_id:
            team = home if side == "home" else away
            lp_by_id[fid] = (pname or "", team or "")

    # Name index for fast lookup: norm_name → [(fotmob_player_id, canonical_name, team)]
    lp_name_index: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for fid, (pname, team) in lp_by_id.items():
        lp_name_index[_norm(pname)].append((fid, pname, team))

    logger.info(f"[Backfill] {len(lp_by_id)} unique FotMob player IDs (with team name)")

    # ── 2. Load PlayerStats without fotmob_player_id
    ps_query = db.query(PlayerStats).filter(
        PlayerStats.fotmob_player_id.is_(None)
    )
    if limit:
        ps_query = ps_query.limit(limit)
    ps_rows = ps_query.all()

    logger.info(f"[Backfill] {len(ps_rows)} PlayerStats rows without fotmob_player_id")

    # Group PlayerStats by norm player_name for disambiguation
    ps_by_name: dict[str, list] = defaultdict(list)
    for ps in db.query(PlayerStats).all():
        ps_by_name[_norm(ps.player_name)].append(ps)

    # ── 3. Match each target PlayerStats row
    for ps in ps_rows:
        try:
            n = _norm(ps.player_name)

            # Already has an ID (shouldn't happen given the filter, but guard anyway)
            if ps.fotmob_player_id:
                results["already_had_id"] += 1
                continue

            # Exact name lookup in FotMob index
            lp_candidates = lp_name_index.get(n, [])
            if not lp_candidates:
                results["no_match"] += 1
                logger.debug(f"  NO_MATCH: {ps.player_name!r} ({ps.team_name})")
                continue

            if len(lp_candidates) > 1:
                # Unlikely (same exact name, different FotMob IDs) — pick by team similarity
                best_fid = max(
                    lp_candidates,
                    key=lambda x: _ratio(_norm(ps.team_name), _norm(x[2])),
                )[0]
            else:
                best_fid = lp_candidates[0][0]

            # Verify this fotmob_player_id → the right PlayerStats row
            # Disambiguate from all PlayerStats rows sharing this name
            all_same_name = ps_by_name.get(n, [])
            if len(all_same_name) == 1:
                chosen, reason = ps, "unique_name"
            else:
                chosen, reason = _disambiguate(all_same_name, nt_leagues, apps_tie_margin)

            if chosen is None:
                logger.info(
                    f"  CANDIDATE: {ps.player_name!r} ({ps.team_name}) → fid={best_fid} "
                    f"reason={reason} — ambiguous, not committed"
                )
                results["candidate_only"] += 1
                continue

            # Only commit to the winning PlayerStats row (chosen)
            if chosen.id != ps.id:
                # This particular ps row lost disambiguation — skip it
                results["no_match"] += 1
                logger.debug(
                    f"  SKIPPED (not winner): {ps.player_name!r} ({ps.team_name}) "
                    f"— winner is ({chosen.team_name}), reason={reason}"
                )
                continue

            # TRUSTED: commit
            if dry_run:
                logger.info(
                    f"  [DRY] TRUSTED: {ps.player_name!r} ({ps.team_name}) "
                    f"← fid={best_fid}  reason={reason}"
                )
            else:
                ps.fotmob_player_id = best_fid
                logger.info(
                    f"  TRUSTED: {ps.player_name!r} ({ps.team_name}) "
                    f"← fid={best_fid}  reason={reason}"
                )
            results["trusted_backfilled"] += 1

        except Exception as exc:
            logger.warning(f"  ERROR processing PlayerStats id={ps.id}: {exc}")
            results["errors"] += 1

    if not dry_run:
        db.commit()
        logger.info(f"[Backfill] committed {results['trusted_backfilled']} TRUSTED rows")
    else:
        logger.info(f"[Backfill] DRY RUN — no changes committed")

    return results


def main() -> None:
    import sys

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    parser = argparse.ArgumentParser(description="Backfill PlayerStats.fotmob_player_id")
    parser.add_argument(
        "--dry-run", action="store_true", default=True,
        help="Preview only, do not write (default: True)"
    )
    parser.add_argument(
        "--commit", action="store_true",
        help="Actually write changes (overrides --dry-run)"
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Limit number of PlayerStats rows to process"
    )
    parser.add_argument(
        "--apps-margin", type=int, default=3,
        help="Minimum apps gap to break multi-club tie (default 3)"
    )
    args = parser.parse_args()

    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        results = run_backfill(
            db,
            dry_run=not args.commit,
            limit=args.limit,
            apps_tie_margin=args.apps_margin,
        )
        print("\n── Backfill summary ──")
        for k, v in results.items():
            print(f"  {k}: {v}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
