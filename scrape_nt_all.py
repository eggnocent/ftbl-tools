"""
Scrape semua NT competition matches dari ESPN API ke DB.
- 2-month chunks (ESPN API limit ~60 hari per request)
- Duplicate handling via sofascore_id check
- Recompute team stats setelah semua match di-scrape
"""
import sys, time, logging
from datetime import date, timedelta

from backend.models.database import get_db, Match, TeamStats
from backend.scraper.espn import NT_COMPETITIONS, _parse_event, BASE_URL, _get
from backend.services.nt_service import recompute_nt_stats

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger(__name__)

# All competitions to scrape — date range per competition
# WC 2026 final: 19 Jul 2026 — end dates extended accordingly.
COMPS = {
    # WC 2026 group stage + knockouts (Jun 12 – Jul 19 2026)
    "FIFA World Cup":                ("2022-06-01", "2026-08-01"),
    # WC qualifiers: all cycles
    "UEFA WC Qualifiers":            ("2022-06-01", "2026-06-01"),
    "CONMEBOL WC Qualifiers":        ("2022-06-01", "2026-06-01"),
    "CONCACAF WC Qualifiers":        ("2022-06-01", "2026-06-01"),
    "AFC WC Qualifiers":             ("2022-06-01", "2026-06-01"),
    "CAF WC Qualifiers":             ("2022-06-01", "2026-06-01"),
    # Continental tournaments
    "Copa America":                  ("2024-06-01", "2024-08-01"),
    "EURO":                          ("2024-06-01", "2024-08-01"),
    "Africa Cup of Nations":         ("2023-12-01", "2024-03-01"),
    "AFC Asian Cup":                 ("2023-12-01", "2024-03-01"),
    # Nations leagues (next cycle starts Sep 2026)
    "UEFA Nations League":           ("2022-06-01", "2026-06-01"),
    "CONCACAF Nations League":       ("2022-06-01", "2026-06-01"),
    # Friendlies — include pre-WC window (May-Jun 2026)
    "FIFA Friendlies":               ("2024-01-01", "2026-08-01"),
}

def _chunk_dates(start_str: str, end_str: str, chunk_days: int = 58):
    """Yield (start, end) date pairs in chunks."""
    start = date.fromisoformat(start_str)
    end = date.fromisoformat(end_str)
    today = date.today()
    if end > today + timedelta(days=30):
        end = today + timedelta(days=30)
    while start < end:
        chunk_end = min(start + timedelta(days=chunk_days), end)
        yield start, chunk_end
        start = chunk_end + timedelta(days=1)

def scrape_competition(comp_name: str, start_str: str, end_str: str, db):
    slug = NT_COMPETITIONS.get(comp_name)
    if not slug:
        log.error(f"Unknown competition: {comp_name}")
        return 0, 0

    total_new = 0
    total_updated = 0

    for chunk_start, chunk_end in _chunk_dates(start_str, end_str):
        date_range = f"{chunk_start.strftime('%Y%m%d')}-{chunk_end.strftime('%Y%m%d')}"
        url = f"{BASE_URL}/{slug}/scoreboard"

        # Pakai `_get` bersama dari espn.py, BUKAN requests.get sendiri: ESPN di
        # belakang Akamai yang mem-fingerprint TLS stack, dan `requests` dibalas 403
        # di setiap request (2026-08-05). Transport tunggal juga berarti retry
        # SYN-drop + impersonation tak perlu diduplikasi di sini.
        data = _get(url, params={"dates": date_range, "limit": 200})
        if data is None:
            log.warning(f"  Gagal ambil {comp_name} {date_range} — skip chunk")
            time.sleep(1)
            continue

        events = data.get("events", [])
        for event in events:
            parsed = _parse_event(event, comp_name)
            if not parsed:
                continue

            espn_id = str(parsed["espn_id"])

            # Check duplicate by ESPN ID
            existing = db.query(Match).filter(Match.sofascore_id == espn_id).first()
            if existing:
                # Update score/status if changed
                changed = False
                if parsed.get("status") and existing.status != parsed["status"]:
                    existing.status = parsed["status"]
                    changed = True
                if parsed.get("home_score") is not None and existing.home_score != parsed.get("home_score"):
                    existing.home_score = parsed["home_score"]
                    existing.away_score = parsed["away_score"]
                    changed = True
                # Update league if different (match appeared in multiple comps)
                if changed:
                    total_updated += 1
                continue

            # Also check by team+date to avoid near-duplicates
            by_teams = db.query(Match).filter(
                Match.home_team == parsed["home_team"],
                Match.away_team == parsed["away_team"],
                Match.match_date == parsed.get("match_date"),
            ).first()
            if by_teams:
                if not by_teams.sofascore_id:
                    by_teams.sofascore_id = espn_id
                total_updated += 1
                continue

            db.add(Match(
                sofascore_id=espn_id,
                home_team=parsed["home_team"],
                away_team=parsed["away_team"],
                match_date=parsed.get("match_date"),
                league=comp_name,
                league_id=parsed.get("league_id"),
                status=parsed.get("status", "scheduled"),
                home_score=parsed.get("home_score"),
                away_score=parsed.get("away_score"),
            ))
            total_new += 1

        time.sleep(0.4)

    db.commit()
    return total_new, total_updated


# _compute_synthetic_xg and recompute_nt_stats moved to backend/services/nt_service.py


def main():
    db = next(get_db())

    grand_new = 0
    grand_updated = 0

    for comp_name, (start, end) in COMPS.items():
        log.info(f"\n{'='*60}")
        log.info(f"Scraping: {comp_name} ({start} → {end})")
        log.info(f"{'='*60}")

        new, updated = scrape_competition(comp_name, start, end, db)
        grand_new += new
        grand_updated += updated
        log.info(f"  → {comp_name}: {new} new, {updated} updated")

    log.info(f"\n{'='*60}")
    log.info(f"TOTAL: {grand_new} new matches, {grand_updated} updated")
    log.info(f"{'='*60}")

    # Summary by competition
    from sqlalchemy import func
    nt_leagues = list(NT_COMPETITIONS.keys())
    results = db.query(
        Match.league,
        func.count(Match.id),
        func.sum(Match.status == "finished").label("finished"),
    ).filter(Match.league.in_(nt_leagues)).group_by(Match.league).all()

    log.info("\nDB summary:")
    total_all = 0
    total_fin = 0
    for league, count, finished in results:
        fin = finished or 0
        log.info(f"  {league}: {count} matches ({fin} finished)")
        total_all += count
        total_fin += fin
    log.info(f"  TOTAL: {total_all} matches ({total_fin} finished)")

    # Recompute stats
    log.info("\nRecomputing NT team stats...")
    saved = recompute_nt_stats(db)

    # Key teams check
    log.info("\nKey teams stats check:")
    for team in ["United States", "Mexico", "Canada", "Brazil", "Argentina",
                 "France", "Germany", "Spain", "England", "Japan",
                 "South Korea", "Saudi Arabia", "Morocco", "Senegal"]:
        ts = db.query(TeamStats).filter(
            TeamStats.team_name == team,
            TeamStats.season == "NT",
        ).first()
        if ts:
            log.info(f"  {team}: {ts.matches_played}mp, GF={ts.avg_goals_for}, GA={ts.avg_goals_against}, form={ts.form}")
        else:
            log.info(f"  {team}: NOT FOUND")


if __name__ == "__main__":
    main()
