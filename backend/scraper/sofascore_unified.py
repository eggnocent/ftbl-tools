"""
Unified Sofascore scraper flow — orchestrate all 4 phases per league.
Phase 1: Team stats (season-level: possession, shots, rating)
Phase 2: Lineups (per match, Sofascore primary + FotMob fallback)
Phase 3: Match stats (finished matches: possession, shots, corners, cards)
Phase 4: H2H (per match with lineup data + event_id)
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
            try:
                before = db.query(TeamStats).filter(
                    TeamStats.league == league,
                    TeamStats.season == season
                ).count()
            finally:
                db.close()

            _save_sofascore_team_stats(league, session=session, season=season)

            db = SessionLocal()
            try:
                after = db.query(TeamStats).filter(
                    TeamStats.league == league,
                    TeamStats.season == season
                ).count()
                matched = db.query(TeamStats).filter(
                    TeamStats.league == league,
                    TeamStats.season == season,
                    TeamStats.avg_possession.isnot(None)
                ).count()
            finally:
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
            return results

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
            try:
                matches = db.query(Match).filter(
                    Match.league == league,
                    Match.status != "scheduled"
                ).all()
            finally:
                db.close()

            sofascore_count = 0
            fotmob_count = 0

            for match in matches:
                if not match.home_team or not match.away_team or not match.match_date:
                    continue

                db = SessionLocal()
                try:
                    existing = db.query(MatchLineup).filter(
                        MatchLineup.match_id == match.id
                    ).first()
                    if existing:
                        continue
                finally:
                    db.close()

                try:
                    event_id, data = sofascore.find_and_scrape(
                        match.home_team, match.away_team, match.match_date
                    )
                    if event_id and data.get("lineups"):
                        lineups = data["lineups"]
                        db = SessionLocal()
                        try:
                            lu = MatchLineup(match_id=match.id, sofascore_event_id=event_id)
                            for side in ("home", "away"):
                                side_data = lineups.get(side) or {}
                                setattr(lu, f"{side}_formation", side_data.get("formation"))
                                setattr(lu, f"{side}_starting", _json.dumps(side_data.get("starting", []), ensure_ascii=False))
                                setattr(lu, f"{side}_bench", _json.dumps(side_data.get("bench", []), ensure_ascii=False))
                                setattr(lu, f"{side}_missing", _json.dumps(side_data.get("missing", []), ensure_ascii=False))
                                setattr(lu, f"{side}_manager", side_data.get("manager"))
                                setattr(lu, f"{side}_form", _json.dumps(side_data.get("form", []), ensure_ascii=False) if side_data.get("form") else None)
                            if data.get("h2h"):
                                lu.h2h_data = _json.dumps(data["h2h"], ensure_ascii=False)
                            db.add(lu)
                            db.commit()
                            sofascore_count += 1
                        finally:
                            db.close()
                        continue
                except Exception as e:
                    logger.debug(f"Sofascore lineup fail {match.home_team} vs {match.away_team}: {e}")

                try:
                    fm_lineup = fotmob.get_last_lineup(match.home_team, match.away_team)
                    if fm_lineup:
                        db = SessionLocal()
                        try:
                            lu = MatchLineup(match_id=match.id)
                            for side in ("home", "away"):
                                side_data = fm_lineup.get(side) or {}
                                setattr(lu, f"{side}_formation", side_data.get("formation"))
                                setattr(lu, f"{side}_starting", _json.dumps(side_data.get("starting", []), ensure_ascii=False))
                                setattr(lu, f"{side}_bench", _json.dumps(side_data.get("bench", []), ensure_ascii=False))
                                setattr(lu, f"{side}_missing", _json.dumps(side_data.get("missing", []), ensure_ascii=False))
                            db.add(lu)
                            db.commit()
                            fotmob_count += 1
                        finally:
                            db.close()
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

        # ─── PHASE 3: Match Statistics (Finished matches) ───
        logger.info(f"[Sofascore] PHASE 3: Match stats for {league} season {season}")
        try:
            db = SessionLocal()
            try:
                matches_with_lineup = db.query(Match).join(
                    MatchLineup, Match.id == MatchLineup.match_id
                ).filter(
                    Match.league == league,
                    Match.status == "finished",
                    MatchLineup.sofascore_event_id.isnot(None)
                ).all()
            finally:
                db.close()

            stats_count = 0
            for match in matches_with_lineup:
                db = SessionLocal()
                try:
                    lineup = db.query(MatchLineup).filter(
                        MatchLineup.match_id == match.id
                    ).first()
                finally:
                    db.close()

                if not lineup or not lineup.sofascore_event_id:
                    continue

                try:
                    stats = sofascore.scrape_match_stats(lineup.sofascore_event_id)
                    if stats:
                        db = SessionLocal()
                        try:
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
                            stats_count += 1
                        finally:
                            db.close()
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

        # ─── PHASE 4: H2H (Per match dengan lineup + event_id) ───
        logger.info(f"[Sofascore] PHASE 4: H2H for {league} season {season}")
        try:
            import json as _json

            db = SessionLocal()
            try:
                lineups_with_event = db.query(MatchLineup).filter(
                    MatchLineup.sofascore_event_id.isnot(None)
                ).all()
            finally:
                db.close()

            h2h_success = 0
            h2h_fotmob_fallback = 0

            for lineup in lineups_with_event:
                db = SessionLocal()
                try:
                    match = db.query(Match).filter(Match.id == lineup.match_id).first()
                finally:
                    db.close()

                if not match or not match.home_team or not match.away_team:
                    continue

                try:
                    logger.debug(f"[H2H] Scraping {match.home_team} vs {match.away_team} (event_id={lineup.sofascore_event_id})")
                    h2h = sofascore.scrape_h2h(
                        event_id=lineup.sofascore_event_id,
                        home_team=match.home_team,
                        away_team=match.away_team
                    )

                    if not h2h.get("home_form") and not h2h.get("events"):
                        logger.debug(f"[H2H] Sofascore kosong → fallback FotMob...")
                        try:
                            from backend.scraper.fotmob_match import scrape_match_by_teams
                            fm = scrape_match_by_teams(match.home_team, match.away_team, match.match_date)
                            fm_h2h = (fm or {}).get("h2h") or {}
                            if fm_h2h.get("home_form") or fm_h2h.get("away_form"):
                                h2h = fm_h2h
                                h2h_fotmob_fallback += 1
                                logger.debug(f"[H2H] FotMob form: home {len(fm_h2h.get('home_form',[]))} / away {len(fm_h2h.get('away_form',[]))}")
                        except Exception as e:
                            logger.debug(f"[H2H] FotMob fallback gagal: {e}")

                    if h2h:
                        db = SessionLocal()
                        try:
                            lu = db.query(MatchLineup).filter(MatchLineup.id == lineup.id).first()
                            if lu:
                                lu.h2h_data = _json.dumps(h2h, ensure_ascii=False)
                                if h2h.get("home_form"):
                                    lu.home_form = _json.dumps(h2h["home_form"], ensure_ascii=False)
                                if h2h.get("away_form"):
                                    lu.away_form = _json.dumps(h2h["away_form"], ensure_ascii=False)
                                db.commit()
                                h2h_success += 1
                                logger.debug(f"[H2H] Updated {match.home_team} vs {match.away_team}")
                        finally:
                            db.close()
                except Exception as e:
                    logger.debug(f"[H2H] Error scraping {lineup.match_id}: {e}")

            results["phases"]["h2h"] = {
                "total_lineups_with_event": len(lineups_with_event),
                "h2h_success": h2h_success,
                "h2h_fotmob_fallback": h2h_fotmob_fallback,
                "failed": len(lineups_with_event) - h2h_success
            }
            logger.info(f"[Sofascore] Phase 4 OK: {h2h_success} H2H updated, {h2h_fotmob_fallback} FotMob fallback")

        except Exception as e:
            logger.error(f"[Sofascore] Phase 4 ERROR: {e}")
            results["errors"].append({"phase": "h2h", "error": str(e)})

    finally:
        session.close()

    return results
