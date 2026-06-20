"""
Backfill PlayerStats.fotmob_player_id from FotMobMatchLineupPlayer.

Mapping tier classification:
  PROVIDER_EXACT   — fotmob_player_id sourced directly from provider identity
                     (explicit ID from profile/lineup page). Safe for production.
                     Currently: none (no player profile scraper yet).
  HEURISTIC        — name+club/apps disambiguation. Safe for shadow features only.
                     Reasons: unique_name, club_preferred, club_preferred_no_cup,
                     club_most_apps, nt_only, nt_most_apps.
  CANDIDATE        — ambiguous (transfer/multi-club tie). NOT committed to DB.

Disambiguation for NT players (appear in both NT and club PlayerStats rows):
  1. Prefer CLUB stats (non-NT league) — more samples, stable form for prediction
  2. Unique non-NT club → HEURISTIC (club_preferred)
  3. Multiple clubs: exclude cups/European comps, pick by most appearances
     unless tied within apps_tie_margin → CANDIDATE
  4. Only NT stats → HEURISTIC (nt_only)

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

# Mapping reasons → tier label stored in PlayerStats.fotmob_mapping_tier
_HEURISTIC_REASONS = frozenset({
    "unique_name",
    "club_preferred",
    "club_preferred_no_cup",
    "club_most_apps",
    "nt_only",
    "nt_most_apps",
})
# Future: PROVIDER_EXACT comes from explicit player profile scraper
_PROVIDER_EXACT_REASONS: frozenset[str] = frozenset()


def _tier_from_reason(reason: str) -> str:
    if reason in _PROVIDER_EXACT_REASONS:
        return "provider_exact"
    if reason in _HEURISTIC_REASONS:
        return "heuristic"
    return "candidate"


def _norm(s: str | None) -> str:
    return (s or "").lower().strip()


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def _is_nt_league(league: str | None, nt_leagues: frozenset[str]) -> bool:
    return bool(league) and league in nt_leagues


def _apps(ps) -> int:
    return getattr(ps, "appearances", None) or 0


def _disambiguate(
    ps_matches: list,
    nt_leagues: frozenset[str],
    apps_tie_margin: int = 3,
) -> tuple[object | None, str]:
    """Choose one PlayerStats row from multiple candidates.

    Returns (chosen_row | None, reason_tag).
    """
    club = [ps for ps in ps_matches if not _is_nt_league(ps.league, nt_leagues)]
    nt   = [ps for ps in ps_matches if _is_nt_league(ps.league, nt_leagues)]

    if not club:
        # Only NT rows
        if len(nt) == 1:
            return nt[0], "nt_only"
        nt_sorted = sorted(nt, key=_apps, reverse=True)
        if len(nt_sorted) >= 2 and _apps(nt_sorted[0]) - _apps(nt_sorted[1]) >= apps_tie_margin:
            return nt_sorted[0], "nt_most_apps"
        return None, "ambiguous_nt_multi"

    if len(club) == 1:
        return club[0], "club_preferred"

    # Multiple club entries → exclude cups and European competitions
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

    a1, a2 = _apps(candidates_sorted[0]), _apps(candidates_sorted[1])
    if a1 - a2 >= apps_tie_margin:
        return candidates_sorted[0], "club_most_apps"

    return None, "ambiguous_club_multi"


def run_backfill(
    db,
    dry_run: bool = True,
    limit: int | None = None,
    apps_tie_margin: int = 3,
) -> dict:
    """Backfill PlayerStats.fotmob_player_id + fotmob_mapping_tier.

    Also re-tags already-backfilled rows that are missing fotmob_mapping_tier.

    Args:
        dry_run:         If True, no DB writes (default).
        limit:           Process at most this many target PlayerStats rows.
        apps_tie_margin: Minimum appearances gap to break a multi-club tie.
    """
    from backend.models.database import FotMobMatchLineupPlayer, PlayerStats, Match
    from backend.scraper.espn import NT_COMPETITIONS

    nt_leagues: frozenset[str] = frozenset(NT_COMPETITIONS)

    results: dict = {
        "provider_exact": 0,
        "heuristic": 0,
        "candidate_skipped": 0,
        "already_had_tier": 0,
        "no_match": 0,
        "errors": 0,
        "dry_run": dry_run,
    }

    # ── 1. Build fotmob_player_id → (player_name, team_name) with team from Match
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

    lp_by_id: dict[str, tuple[str, str]] = {}
    for fid, pname, side, home, away in lp_rows:
        if fid and fid not in lp_by_id:
            lp_by_id[fid] = (pname or "", home if side == "home" else away or "")

    lp_name_index: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for fid, (pname, team) in lp_by_id.items():
        lp_name_index[_norm(pname)].append((fid, pname, team))

    logger.info(f"[Backfill] {len(lp_by_id)} unique FotMob player IDs (with team)")

    # ── 2. Build name → all PlayerStats for disambiguation
    ps_by_name: dict[str, list] = defaultdict(list)
    for ps in db.query(PlayerStats).all():
        ps_by_name[_norm(ps.player_name)].append(ps)

    # ── 3. Target rows: without fotmob_player_id OR with id but missing tier
    ps_query = db.query(PlayerStats).filter(
        (PlayerStats.fotmob_player_id.isnot(None) & PlayerStats.fotmob_mapping_tier.is_(None))
        | PlayerStats.fotmob_player_id.is_(None)
    )
    if limit:
        ps_query = ps_query.limit(limit)
    ps_rows = ps_query.all()

    logger.info(f"[Backfill] {len(ps_rows)} PlayerStats rows to process (no id or no tier)")

    for ps in ps_rows:
        try:
            n = _norm(ps.player_name)

            # Re-tag already-backfilled rows that just need tier
            if ps.fotmob_player_id and ps.fotmob_mapping_tier is None:
                # Can't reconstruct reason from just the ID — tag as heuristic (safe default)
                if not dry_run:
                    ps.fotmob_mapping_tier = "heuristic"
                    logger.info(
                        f"  TIER_TAG: {ps.player_name!r} ({ps.team_name}) "
                        f"← existing fid={ps.fotmob_player_id} tagged heuristic"
                    )
                results["already_had_tier"] += 1
                continue

            # Exact name lookup in FotMob index
            lp_candidates = lp_name_index.get(n, [])
            if not lp_candidates:
                results["no_match"] += 1
                continue

            best_fid = (
                max(lp_candidates, key=lambda x: _ratio(_norm(ps.team_name), _norm(x[2])))[0]
                if len(lp_candidates) > 1
                else lp_candidates[0][0]
            )

            # Disambiguate among all PlayerStats rows sharing this name
            all_same_name = ps_by_name.get(n, [])
            chosen, reason = (ps, "unique_name") if len(all_same_name) == 1 else _disambiguate(all_same_name, nt_leagues, apps_tie_margin)

            if chosen is None:
                logger.info(
                    f"  CANDIDATE: {ps.player_name!r} ({ps.team_name}) → fid={best_fid} "
                    f"reason={reason} — ambiguous, not committed"
                )
                results["candidate_skipped"] += 1
                continue

            if chosen.id != ps.id:
                results["no_match"] += 1
                continue

            tier = _tier_from_reason(reason)
            if dry_run:
                logger.info(
                    f"  [DRY] {tier.upper()}: {ps.player_name!r} ({ps.team_name}) "
                    f"← fid={best_fid}  reason={reason}"
                )
            else:
                ps.fotmob_player_id   = best_fid
                ps.fotmob_mapping_tier = tier
                logger.info(
                    f"  {tier.upper()}: {ps.player_name!r} ({ps.team_name}) "
                    f"← fid={best_fid}  reason={reason}"
                )
            results[tier] += 1

        except Exception as exc:
            logger.warning(f"  ERROR PlayerStats id={ps.id}: {exc}")
            results["errors"] += 1

    if not dry_run:
        db.commit()
        logger.info(
            f"[Backfill] committed: provider_exact={results['provider_exact']} "
            f"heuristic={results['heuristic']} tier_tag={results['already_had_tier']}"
        )
    else:
        logger.info("[Backfill] DRY RUN — no changes committed")

    return results


def main() -> None:
    import sys
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(description="Backfill PlayerStats.fotmob_player_id + tier")
    parser.add_argument("--dry-run", action="store_true", default=True)
    parser.add_argument("--commit", action="store_true", help="Write changes (overrides --dry-run)")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--apps-margin", type=int, default=3)
    args = parser.parse_args()

    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        results = run_backfill(db, dry_run=not args.commit, limit=args.limit, apps_tie_margin=args.apps_margin)
        print("\n── Backfill summary ──")
        for k, v in results.items():
            print(f"  {k}: {v}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
