"""
FBref scraper — Playwright Firefox (bypasses Cloudflare 403).
Provides season-level team stats: xG, xGA, goals, and home/away split.

Intentionally does NOT use requests / BeautifulSoup alone — FBref returns 403
for non-browser clients.  A full Firefox browser context is required.
"""
import re
import random
import time
import logging
from datetime import datetime
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# ─── League catalogue ─────────────────────────────────────────────────────────
# key  = ESPN league name (used as TeamStats.league)
# id   = FBref competition ID
# slug = URL path segment used by FBref
LEAGUES: dict[str, dict] = {
    # ── Top 5 European leagues ────────────────────────────────────────────────
    "Premier League":       {"id": "9",   "slug": "Premier-League"},
    "La Liga":              {"id": "12",  "slug": "La-Liga"},
    "Serie A":              {"id": "11",  "slug": "Serie-A"},
    "Bundesliga":           {"id": "20",  "slug": "Bundesliga"},
    "Ligue 1":              {"id": "13",  "slug": "Ligue-1"},
    # ── English lower leagues ─────────────────────────────────────────────────
    "Championship":         {"id": "10",  "slug": "Championship"},
    "League One":           {"id": "15",  "slug": "League-One"},
    "League Two":           {"id": "16",  "slug": "League-Two"},
    # ── Second divisions ──────────────────────────────────────────────────────
    "2. Bundesliga":        {"id": "33",  "slug": "2-Bundesliga"},
    "La Liga 2":            {"id": "17",  "slug": "Segunda-Division"},
    "Serie B":              {"id": "18",  "slug": "Serie-B"},
    "Ligue 2":              {"id": "60",  "slug": "Ligue-2"},
    # ── Other European top leagues ────────────────────────────────────────────
    "Primeira Liga":        {"id": "32",  "slug": "Primeira-Liga"},
    "Eredivisie":           {"id": "23",  "slug": "Eredivisie"},
    "Eerste Divisie":       {"id": "131", "slug": "Eerste-Divisie"},
    "Süper Lig":            {"id": "26",  "slug": "Super-Lig"},
    "Belgian Pro League":   {"id": "37",  "slug": "Belgian-Pro-League"},
    "Scottish Premiership": {"id": "40",  "slug": "Scottish-Premiership"},
    "Hungarian NB I":       {"id": "46",  "slug": "Hungarian-OTP-Bank-Liga"},
    # ── European competitions ─────────────────────────────────────────────────
    "Champions League":     {"id": "8",   "slug": "Champions-League"},
    "Europa League":        {"id": "19",  "slug": "Europa-League"},
    "Conference League":    {"id": "882", "slug": "UEFA-Europa-Conference-League"},
    # ── Domestic cups ─────────────────────────────────────────────────────────
    "FA Cup":               {"id": "514", "slug": "FA-Cup"},
    "Copa del Rey":         {"id": "569", "slug": "Copa-del-Rey"},
    "Coppa Italia":         {"id": "529", "slug": "Coppa-Italia"},
    "DFB-Pokal":            {"id": "521", "slug": "DFB-Pokal"},
    # ── Indonesian leagues ────────────────────────────────────────────────────
    "Liga 1":               {"id": "44",  "slug": "Liga-1"},
}

BASE_URL = "https://fbref.com"

_FF_UA = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0"
)


# ─── Public API ───────────────────────────────────────────────────────────────

def scrape_team_stats(league_name: str) -> list[dict]:
    """
    Scrape squad-level season stats from FBref for *league_name*.

    Returns a list of dicts whose keys map 1-to-1 to TeamStats ORM columns
    (safe to pass directly to ``setattr``).  Home/away split fields are
    included when FBref's home-and-away sub-page is reachable.

    Args:
        league_name: Must match a key in ``LEAGUES`` (= ESPN display name).

    Returns:
        List of team stat dicts, empty on error.
    """
    league = LEAGUES.get(league_name)
    if not league:
        logger.error("FBref: unknown league '%s'", league_name)
        return []

    lid  = league["id"]
    slug = league["slug"]

    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.firefox.launch(headless=True)
            try:
                ctx = browser.new_context(
                    user_agent=_FF_UA,
                    viewport={"width": 1366, "height": 768},
                    locale="en-US",
                    extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
                )
                page = ctx.new_page()
                page.set_default_timeout(60_000)

                # ── Page 1: overall squad stats ───────────────────────────────
                url1 = f"{BASE_URL}/en/comps/{lid}/stats/{slug}-Stats"
                logger.info("FBref overall: %s", url1)
                page.goto(url1, wait_until="domcontentloaded")
                time.sleep(random.uniform(3, 6))

                results = _parse_overall_stats(page.content(), league_name, lid)

                if not results:
                    logger.warning("FBref: no squads parsed for %s", league_name)
                    return []

                # ── Page 2: home/away split ───────────────────────────────────
                delay = random.uniform(8, 15)
                logger.info("FBref: waiting %.1fs before home/away page", delay)
                time.sleep(delay)

                url2 = f"{BASE_URL}/en/comps/{lid}/home-and-away/{slug}-Stats"
                logger.info("FBref home/away: %s", url2)
                try:
                    page.goto(url2, wait_until="domcontentloaded")
                    time.sleep(random.uniform(3, 6))
                    _merge_home_away_split(results, page.content())
                except Exception as exc:
                    logger.warning(
                        "FBref home/away failed for %s (%s) — continuing without split",
                        league_name, exc,
                    )

                logger.info("FBref: scraped %d teams for %s", len(results), league_name)
                return results
            finally:
                browser.close()

    except Exception as exc:
        logger.error("FBref scrape_team_stats error for %s: %s", league_name, exc)
        return []


def scrape_fixtures(league_name: str) -> list[dict]:
    """
    Stub — ESPN is the primary fixture source; this function is kept so
    existing imports in routes.py do not break.
    """
    logger.info("FBref.scrape_fixtures: no-op (ESPN handles fixtures)")
    return []


# ─── HTML parsers ─────────────────────────────────────────────────────────────

def _parse_overall_stats(html: str, league_name: str, league_id: str) -> list[dict]:
    """Parse stats_squads_standard_for (and _against) from the main stats page."""
    soup = BeautifulSoup(html, "html.parser")
    season = _get_current_season()

    for_tbl = _find_table(soup, "stats_squads_standard_for")
    if not for_tbl:
        logger.warning("FBref: table stats_squads_standard_for not found for %s", league_name)
        return []

    results_map: dict[str, dict] = {}

    for tr in _tbody_rows(for_tbl):
        squad_cell = tr.find("td", {"data-stat": "team"})
        if not squad_cell:
            continue
        squad = squad_cell.get_text(strip=True)
        if not squad or squad.lower() in ("", "squad"):
            continue

        fbref_team_id: str | None = None
        a_tag = squad_cell.find("a")
        if a_tag and a_tag.get("href"):
            m = re.search(r"/squads/([a-f0-9]+)/", a_tag["href"])
            if m:
                fbref_team_id = m.group(1)

        mp  = _td_int(tr,  "games")
        gf  = _td_int(tr,  "goals")
        ga  = _td_int(tr,  "goals_against")   # may be None if column absent
        xg  = _td_float(tr, "xg")
        xga = _td_float(tr, "xga")

        results_map[squad] = {
            "team_name":        squad,
            "league":           league_name,
            "league_id":        league_id,
            "season":           season,
            "fbref_team_id":    fbref_team_id,
            "matches_played":   mp,
            "goals_for":        gf,
            "goals_against":    ga,
            "xg":               xg,
            "xga":              xga,
            "xg_per_match":     _per(xg,  mp),
            "xga_per_match":    _per(xga, mp),
            "avg_goals_for":    _per(gf,  mp),
            "avg_goals_against": _per(ga, mp),
            # home/away — filled later by _merge_home_away_split
            "xg_home_pm":  None,
            "xga_home_pm": None,
            "gf_home_pm":  None,
            "ga_home_pm":  None,
            "xg_away_pm":  None,
            "xga_away_pm": None,
            "gf_away_pm":  None,
            "ga_away_pm":  None,
        }

    # Supplement GA from the "against" table if not already present
    against_tbl = _find_table(soup, "stats_squads_standard_against")
    if against_tbl:
        for tr in _tbody_rows(against_tbl):
            squad_cell = tr.find("td", {"data-stat": "team"})
            if not squad_cell:
                continue
            squad = squad_cell.get_text(strip=True)
            r = results_map.get(squad)
            if not r:
                continue
            # In the "against" table "goals" = opponents' goals = GA for this squad
            ga_against = _td_int(tr, "goals")
            if r["goals_against"] is None and ga_against is not None:
                r["goals_against"]    = ga_against
                r["avg_goals_against"] = _per(ga_against, r["matches_played"])

    return list(results_map.values())


def _merge_home_away_split(results: list[dict], html: str) -> None:
    """
    Parse home-and-away split page and mutate results in-place.

    FBref home-and-away pages contain four tables:
      stats_squads_home_for, stats_squads_home_against,
      stats_squads_away_for, stats_squads_away_against
    """
    soup = BeautifulSoup(html, "html.parser")
    by_team: dict[str, dict] = {r["team_name"]: r for r in results}

    _apply_venue_table(soup, by_team, "home", "for")
    _apply_venue_table(soup, by_team, "home", "against")
    _apply_venue_table(soup, by_team, "away", "for")
    _apply_venue_table(soup, by_team, "away", "against")


def _apply_venue_table(
    soup: BeautifulSoup,
    by_team: dict[str, dict],
    venue: str,    # "home" | "away"
    side: str,     # "for" | "against"
) -> None:
    """Read one venue/side table and write split stats into matching team dicts."""
    tbl = _find_table(soup, f"stats_squads_{venue}_{side}")
    if not tbl:
        logger.debug("FBref: table stats_squads_%s_%s not found", venue, side)
        return

    for tr in _tbody_rows(tbl):
        squad_cell = tr.find("td", {"data-stat": "team"})
        if not squad_cell:
            continue
        squad = squad_cell.get_text(strip=True)
        r = by_team.get(squad)
        if not r:
            continue

        mp  = _td_int(tr,  "games")
        gf  = _td_int(tr,  "goals")
        xg  = _td_float(tr, "xg")
        xga = _td_float(tr, "xga")

        if venue == "home" and side == "for":
            r["xg_home_pm"] = _per(xg, mp)
            r["gf_home_pm"] = _per(gf, mp)
            # xGA in "for" table = expected goals the team concedes
            r["xga_home_pm"] = _per(xga, mp)

        elif venue == "home" and side == "against":
            # "goals" in the "against" table = actual GA for this venue
            r["ga_home_pm"] = _per(gf, mp)  # gf here = opponent goals = GA
            # fill xga_home_pm from against if still None
            if r["xga_home_pm"] is None:
                r["xga_home_pm"] = _per(xga, mp)

        elif venue == "away" and side == "for":
            r["xg_away_pm"] = _per(xg, mp)
            r["gf_away_pm"] = _per(gf, mp)
            r["xga_away_pm"] = _per(xga, mp)

        elif venue == "away" and side == "against":
            r["ga_away_pm"] = _per(gf, mp)
            if r["xga_away_pm"] is None:
                r["xga_away_pm"] = _per(xga, mp)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _find_table(soup: BeautifulSoup, table_id: str):
    """Find a table by exact id, with fallback regex search."""
    tbl = soup.find("table", {"id": table_id})
    if not tbl:
        tbl = soup.find("table", id=re.compile(re.escape(table_id)))
    return tbl


def _tbody_rows(table) -> list:
    """Return all <tr> from <tbody>, skipping sub-header rows."""
    tbody = table.find("tbody")
    if not tbody:
        return []
    return [
        tr for tr in tbody.find_all("tr")
        if "thead" not in tr.get("class", [])
        and "spacer" not in tr.get("class", [])
    ]


def _td_int(tr, data_stat: str) -> int | None:
    td = tr.find("td", {"data-stat": data_stat})
    if not td:
        return None
    txt = td.get_text(strip=True)
    try:
        return int(float(txt))
    except (ValueError, TypeError):
        return None


def _td_float(tr, data_stat: str) -> float | None:
    td = tr.find("td", {"data-stat": data_stat})
    if not td:
        return None
    txt = td.get_text(strip=True)
    try:
        return float(txt)
    except (ValueError, TypeError):
        return None


def _per(value, mp: int | None, decimals: int = 3) -> float | None:
    """Return value/mp rounded to *decimals*, or None if either is falsy."""
    if value is None or not mp:
        return None
    try:
        return round(float(value) / int(mp), decimals)
    except (ZeroDivisionError, TypeError, ValueError):
        return None


def _get_current_season() -> str:
    now = datetime.utcnow()
    if now.month >= 7:
        return f"{now.year}-{now.year + 1}"
    return f"{now.year - 1}-{now.year}"
