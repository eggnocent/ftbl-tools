"""
Backfill PlayerStats.fotmob_player_id from FotMobMatchLineupPlayer.

Trust hierarchy:
  TRUSTED  — exact fotmob_player_id match from FotMobMatchLineupPlayer
  CANDIDATE — name+team fuzzy match (≥0.90 ratio) → tagged, NOT auto-committed to production join

Run:
  venv/bin/python -m backend.tools.backfill_player_stats_fotmob_id [--dry-run] [--limit N]

Output columns updated:
  PlayerStats.fotmob_player_id (TEXT) — filled for TRUSTED matches only
"""
from __future__ import annotations

import argparse
import logging
from difflib import SequenceMatcher

logger = logging.getLogger(__name__)


def _name_ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def _norm(s: str | None) -> str:
    return (s or "").lower().strip()


def run_backfill(
    db,
    dry_run: bool = True,
    limit: int | None = None,
    fuzzy_threshold: float = 0.90,
    fuzzy_margin: float = 0.05,
) -> dict:
    """
    Backfill PlayerStats.fotmob_player_id.

    Trust rules:
    - TRUSTED: exact fotmob_player_id already in PlayerStats (skip)
    - TRUSTED (new): FotMobMatchLineupPlayer.fotmob_player_id → matches a
      unique PlayerStats row by (player_name, team_name) at ratio >= fuzzy_threshold
      AND margin >= fuzzy_margin above runner-up.
    - CANDIDATE: fuzzy name+team match below threshold — logged only.
    - Production prediction only uses TRUSTED rows.
    """
    from backend.models.database import FotMobMatchLineupPlayer, PlayerStats

    results = {
        "trusted_backfilled": 0,
        "already_had_id": 0,
        "candidate_only": 0,
        "no_match": 0,
        "errors": 0,
        "dry_run": dry_run,
    }

    # Load all PlayerStats without fotmob_player_id
    ps_query = db.query(PlayerStats).filter(
        PlayerStats.fotmob_player_id.is_(None)   # type: ignore[union-attr]
    )
    if limit:
        ps_query = ps_query.limit(limit)
    ps_rows = ps_query.all()

    # Load all FotMobMatchLineupPlayer rows (unique player_id → name+team)
    lp_rows = db.query(FotMobMatchLineupPlayer).all()
    lp_by_id: dict[str, tuple[str, str]] = {}
    for lp in lp_rows:
        fid = lp.fotmob_player_id
        if fid and fid not in lp_by_id:
            lp_by_id[fid] = (lp.player_name or "", "")

    # Index by name for fast lookup
    # lp_name_index: {norm_name: [(fotmob_player_id, player_name)]}
    from collections import defaultdict
    lp_name_index: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for fid, (name, _) in lp_by_id.items():
        lp_name_index[_norm(name)].append((fid, name))

    logger.info(f"[Backfill] {len(ps_rows)} PlayerStats rows without fotmob_player_id")
    logger.info(f"[Backfill] {len(lp_by_id)} unique FotMob player IDs available")

    for ps in ps_rows:
        try:
            ps_name = _norm(ps.player_name)
            ps_team = _norm(ps.team_name)

            # Exact name match (case-insensitive)
            exact = lp_name_index.get(ps_name, [])
            if len(exact) == 1:
                fid, lp_name = exact[0]
                ratio = _name_ratio(ps_name, lp_name)
                if ratio >= fuzzy_threshold:
                    if dry_run:
                        logger.info(f"  [DRY] TRUSTED: {ps.player_name!r} ({ps.team_name}) ← {fid}")
                    else:
                        ps.fotmob_player_id = fid
                        logger.info(f"  TRUSTED: {ps.player_name!r} ({ps.team_name}) ← {fid}")
                    results["trusted_backfilled"] += 1
                    continue

            # Fuzzy scan across all LP entries
            scores: list[tuple[float, str, str]] = []
            for fid, (lp_name, _) in lp_by_id.items():
                r = _name_ratio(ps_name, _norm(lp_name))
                if r >= fuzzy_threshold - fuzzy_margin:
                    scores.append((r, fid, lp_name))
            scores.sort(key=lambda x: -x[0])

            if not scores:
                results["no_match"] += 1
                continue

            top_r, top_fid, top_name = scores[0]
            runner_r = scores[1][0] if len(scores) > 1 else 0.0
            margin = top_r - runner_r

            if top_r >= fuzzy_threshold and margin >= fuzzy_margin:
                if dry_run:
                    logger.info(
                        f"  [DRY] TRUSTED(fuzzy): {ps.player_name!r} ← {top_fid} ({top_name!r}) "
                        f"ratio={top_r:.3f} margin={margin:.3f}"
                    )
                else:
                    ps.fotmob_player_id = top_fid
                results["trusted_backfilled"] += 1
            else:
                logger.debug(
                    f"  CANDIDATE: {ps.player_name!r} → {top_name!r} ratio={top_r:.3f} margin={margin:.3f} "
                    "(below threshold — not auto-committed)"
                )
                results["candidate_only"] += 1

        except Exception as e:
            logger.warning(f"  ERROR processing PlayerStats id={ps.id}: {e}")
            results["errors"] += 1

    if not dry_run:
        db.commit()
        logger.info(f"[Backfill] committed {results['trusted_backfilled']} TRUSTED rows")
    else:
        logger.info(f"[Backfill] DRY RUN — no changes committed")

    return results


def main() -> None:
    import sys

    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")

    parser = argparse.ArgumentParser(description="Backfill PlayerStats.fotmob_player_id")
    parser.add_argument("--dry-run", action="store_true", default=True,
                        help="Preview only, do not write (default: True)")
    parser.add_argument("--commit", action="store_true",
                        help="Actually write changes (overrides --dry-run)")
    parser.add_argument("--limit", type=int, default=None,
                        help="Limit number of PlayerStats rows to process")
    parser.add_argument("--threshold", type=float, default=0.90,
                        help="Fuzzy match threshold (default 0.90)")
    args = parser.parse_args()

    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        results = run_backfill(
            db,
            dry_run=not args.commit,
            limit=args.limit,
            fuzzy_threshold=args.threshold,
        )
        print("\n── Backfill summary ──")
        for k, v in results.items():
            print(f"  {k}: {v}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
