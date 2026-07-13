"""
Unified Sofascore scraper flow — orchestrate all 4 phases per league.
Phase 1: Team stats (season-level: possession, shots, rating)
Phase 2: Lineups (per match, Sofascore primary + FotMob fallback)
Phase 3: Match stats (finished matches: possession, shots, corners, cards)
Phase 4: H2H (optional: recent head-to-head records)
"""
import logging
from backend.scraper.sofascore_http import make_session, SofascoreChallengeError
from backend.scraper.sofascore_team_stats import scrape_league_team_stats
from backend.scraper import sofascore, fotmob
from backend.models.database import SessionLocal, Match, MatchLineup, MatchStatistics, TeamStats

logger = logging.getLogger(__name__)

def scrape_sofascore_full_flow(league: str, season: str | None = None) -> dict:
    """
    Scrape entire Sofascore data for one league: team stats, lineups, match
    stats, H2H. Sofascore primary source; FotMob fallback for lineups only.

    Returns: {
        "league": str,
        "season": str,
        "phases": {
            "team_stats": {"rows_before": int, "rows_after": int, "matched": int, ...},
            "lineups": {"scraped": int, "sofascore": int, "fotmob_fallback": int, ...},
            "match_stats": {"updated": int, ...},
            "h2h": {"records_added": int, ...}
        },
        "errors": [{"phase": str, "error": str}, ...]
    }
    """
    from backend.scraper.espn import canonical_season

    season = season or canonical_season(league)
    results = {
        "league": league,
        "season": season,
        "phases": {},
        "errors": []
    }

    # Share session across all phases
    session = make_session()

    try:
        # ─── PHASE 1: Team Stats (Season-level) ───
        logger.info(f"[Sofascore] PHASE 1: Team stats for {league} season {season}")
        try:
            from backend.api.routes import _save_sofascore_team_stats
            db = SessionLocal()
            before = db.query(TeamStats).filter(
                TeamStats.league == league,
                TeamStats.season == season
            ).count()
            db.close()

            _save_sofascore_team_stats(league, session=session, season=season)

            db = SessionLocal()
            after = db.query(TeamStats).filter(
                TeamStats.league == league,
                TeamStats.season == season
            ).count()
            matched = db.query(TeamStats).filter(
                TeamStats.league == league,
                TeamStats.season == season,
                TeamStats.avg_possession.isnot(None)
            ).count()
            db.close()

            results["phases"]["team_stats"] = {
                "rows_before": before,
                "rows_after": after,
                "delta": after - before,
                "matched_poss": matched
            }
            logger.info(f"[Sofascore] Phase 1 OK: {before}->{after} rows, {matched} with avg_possession")
        except SofascoreChallengeError as e:
            logger.error(f"[Sofascore] Phase 1 CRITICAL FAIL: {e}")
            results["errors"].append({"phase": "team_stats", "error": str(e)})
            session.close()
            return results  # Abort if Phase 1 fails

        except Exception as e:
            logger.error(f"[Sofascore] Phase 1 ERROR: {e}")
            results["errors"].append({"phase": "team_stats", "error": str(e)})
            session.close()
            return results

        # ─── PHASE 2: Lineups (Per match, Sofascore primary + FotMob fallback) ───
        logger.info(f"[Sofascore] PHASE 2: Lineups for {league} season {season}")
        try:
            import json as _json

            db = SessionLocal()
            matches = db.query(Match).filter(
                Match.league == league,
                Match.status != "scheduled"  # Only past/live matches have lineups
            ).all()
            db.close()

            sofascore_count = 0
            fotmob_count = 0

            for match in matches:
                if not match.home_team or not match.away_team or not match.match_date:
                    continue

                # Check if lineup already exists
                db = SessionLocal()
                existing = db.query(MatchLineup).filter(
                    MatchLineup.match_id == match.id
                ).first()
                db.close()

                if existing:
                    continue  # Skip, already have lineup

                # Try Sofascore first: find_and_scrape returns (event_id, {lineups, statistics, ...})
                try:
                    event_id, data = sofascore.find_and_scrape(
                        match.home_team, match.away_team, match.match_date
                    )
                    if event_id and data.get("lineups"):
                        lineups = data["lineups"]
                        db = SessionLocal()
                        lu = MatchLineup(match_id=match.id, sofascore_event_id=event_id)

                        # Map Sofascore lineups → MatchLineup schema fields
                        for side in ("home", "away"):
                            side_data = lineups.get(side) or {}
                            setattr(lu, f"{side}_formation", side_data.get("formation"))
                            setattr(lu, f"{side}_starting", _json.dumps(side_data.get("starting", []), ensure_ascii=False))
                            setattr(lu, f"{side}_bench", _json.dumps(side_data.get("bench", []), ensure_ascii=False))
                            setattr(lu, f"{side}_missing", _json.dumps(side_data.get("missing", []), ensure_ascii=False))
                            setattr(lu, f"{side}_manager", side_data.get("manager"))
                            setattr(lu, f"{side}_form", _json.dumps(side_data.get("form", []), ensure_ascii=False) if side_data.get("form") else None)

                        # Add H2H if available
                        if data.get("h2h"):
                            lu.h2h_data = _json.dumps(data["h2h"], ensure_ascii=False)

                        db.add(lu)
                        db.commit()
                        db.close()
                        sofascore_count += 1
                        continue
                except Exception as e:
                    logger.debug(f"Sofascore lineup fail {match.home_team} vs {match.away_team}: {e}")

                # FotMob fallback: get_last_lineup returns {home: {starting, bench, ...}, away: {...}}
                try:
                    fm_lineup = fotmob.get_last_lineup(match.home_team, match.away_team)
                    if fm_lineup:
                        db = SessionLocal()
                        lu = MatchLineup(match_id=match.id)  # No sofascore_event_id

                        for side in ("home", "away"):
                            side_data = fm_lineup.get(side) or {}
                            setattr(lu, f"{side}_formation", side_data.get("formation"))
                            setattr(lu, f"{side}_starting", _json.dumps(side_data.get("starting", []), ensure_ascii=False))
                            setattr(lu, f"{side}_bench", _json.dumps(side_data.get("bench", []), ensure_ascii=False))
                            setattr(lu, f"{side}_missing", _json.dumps(side_data.get("missing", []), ensure_ascii=False))

                        db.add(lu)
                        db.commit()
                        db.close()
                        fotmob_count += 1
                except Exception as e:
                    logger.debug(f"FotMob lineup fail {match.home_team} vs {match.away_team}: {e}")

            results["phases"]["lineups"] = {
                "total_matches": len(matches),
                "sofascore": sofascore_count,
                "fotmob_fallback": fotmob_count,
                "failed": len(matches) - sofascore_count - fotmob_count
            }
            logger.info(f"[Sofascore] Phase 2 OK: {sofascore_count} Sofascore, {fotmob_count} FotMob")

        except Exception as e:
            logger.error(f"[Sofascore] Phase 2 ERROR: {e}")
            results["errors"].append({"phase": "lineups", "error": str(e)})
            # Continue to Phase 3 (Phase 2 non-critical)

        # ─── PHASE 3: Match Statistics (Finished matches) ───
        logger.info(f"[Sofascore] PHASE 3: Match stats for {league} season {season}")
        try:
            db = SessionLocal()
            # Only finished matches with sofascore_event_id
            matches_with_lineup = db.query(Match).join(
                MatchLineup, Match.id == MatchLineup.match_id
            ).filter(
                Match.league == league,
                Match.status == "finished",
                MatchLineup.sofascore_event_id.isnot(None)
            ).all()
            db.close()

            stats_count = 0
            for match in matches_with_lineup:
                db = SessionLocal()
                lineup = db.query(MatchLineup).filter(
                    MatchLineup.match_id == match.id
                ).first()
                db.close()

                if not lineup or not lineup.sofascore_event_id:
                    continue

                try:
                    # Scrape match stats
                    stats = sofascore.scrape_match_stats(lineup.sofascore_event_id)
                    if stats:
                        db = SessionLocal()
                        # Upsert MatchStatistics
                        existing = db.query(MatchStatistics).filter(
                            MatchStatistics.match_id == match.id
                        ).first()
                        if existing:
                            for key, val in stats.items():
                                setattr(existing, key, val)
                        else:
                            stats["match_id"] = match.id
                            db_stats = MatchStatistics(**stats)
                            db.add(db_stats)
                        db.commit()
                        db.close()
                        stats_count += 1
                except Exception as e:
                    logger.debug(f"Match stats fail event_id {lineup.sofascore_event_id}: {e}")

            results["phases"]["match_stats"] = {
                "total_finished": len(matches_with_lineup),
                "updated": stats_count
            }
            logger.info(f"[Sofascore] Phase 3 OK: {stats_count} match stats updated")

        except Exception as e:
            logger.error(f"[Sofascore] Phase 3 ERROR: {e}")
            results["errors"].append({"phase": "match_stats", "error": str(e)})

        # ─── PHASE 4: H2H (Optional — skipped untuk sekarang, complexity high) ───
        logger.info(f"[Sofascore] PHASE 4: H2H skipped (manual flow only for now)")
        results["phases"]["h2h"] = {
            "status": "skipped",
            "reason": "H2H scrape run via manual routes.py, not in unified flow yet"
        }

    finally:
        session.close()

    return results
