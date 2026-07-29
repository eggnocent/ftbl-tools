"""
Understat scraper via Playwright.
Mengambil teamsData dan datesData yang di-embed sebagai JS variable.
Data mencakup: xG, xGA, ppda (pressing), goals, form, H2H.
"""

import logging
import time
from datetime import datetime

from backend.scraper.espn import canonical_season

logger = logging.getLogger(__name__)

LEAGUES = {
    "Premier League":        "EPL",
    "La Liga":               "La_liga",
    "Serie A":               "Serie_A",
    "Bundesliga":            "Bundesliga",
    "Ligue 1":               "Ligue_1",
    "Russian Premier League": "RFPL",
    "Eredivisie":            "Eredivisie",
}

GECKODRIVER = "/home/egnooc/.wdm/drivers/geckodriver/linux64/v0.36.0/geckodriver"
USER_AGENT  = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"


def _get_page_data(url: str) -> dict:
    """Buka halaman Understat dengan Playwright dan extract JS variables."""
    from playwright.sync_api import sync_playwright

    result = {}
    with sync_playwright() as p:
        browser = p.firefox.launch(headless=True)
        page = browser.new_page(user_agent=USER_AGENT)
        try:
            page.goto(url, timeout=30000, wait_until="domcontentloaded")
            time.sleep(4)  # tunggu JS selesai populate variables

            for var in ["teamsData", "datesData", "playersData"]:
                try:
                    val = page.evaluate(
                        f"() => typeof {var} !== 'undefined' ? {var} : null"
                    )
                    if val is not None:
                        result[var] = val
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"Playwright error loading {url}: {e}")
        finally:
            page.close()
            browser.close()

    return result


def scrape_team_stats(league_name: str) -> list[dict]:
    """
    Scrape statistik tim dari Understat untuk satu liga.
    Return list of dict kompatibel dengan schema TeamStats.
    """
    league_code = LEAGUES.get(league_name)
    if not league_code:
        logger.error(f"League '{league_name}' tidak didukung Understat")
        return []

    url = f"https://understat.com/league/{league_code}"
    logger.info(f"Scraping Understat team stats: {url}")

    data = _get_page_data(url)
    teams_data = data.get("teamsData")

    if not teams_data:
        logger.error(f"teamsData tidak ditemukan untuk {league_name}")
        return []

    season = canonical_season(league_name)
    results = []
    for _team_id, team in teams_data.items():
        history = team.get("history", [])
        if not history:
            continue

        mp = len(history)
        gf  = sum(int(h.get("scored",  0)) for h in history)
        ga  = sum(int(h.get("missed",  0)) for h in history)
        xg  = sum(float(h.get("xG",   0)) for h in history)
        xga = sum(float(h.get("xGA",  0)) for h in history)

        # Form 5 match terakhir (W/D/L)
        form_str = ""
        for h in history[-5:]:
            pts = int(h.get("pts", 0))
            form_str += "W" if pts == 3 else ("D" if pts == 1 else "L")

        # Statistik 5 match terakhir
        last5 = history[-5:] if len(history) >= 5 else history
        n5 = len(last5)
        xg_l5  = round(sum(float(h.get("xG",  0)) for h in last5) / n5, 3) if n5 else None
        xga_l5 = round(sum(float(h.get("xGA", 0)) for h in last5) / n5, 3) if n5 else None
        gf_l5  = round(sum(int(h.get("scored", 0)) for h in last5) / n5, 2) if n5 else None
        ga_l5  = round(sum(int(h.get("missed", 0)) for h in last5) / n5, 2) if n5 else None

        # Venue split: h_a = "h" (kandang) atau "a" (tandang)
        home_hist = [h for h in history if h.get("h_a") == "h"]
        away_hist = [h for h in history if h.get("h_a") == "a"]
        nh, na = len(home_hist), len(away_hist)

        def _avg_field(hist, field, fn=float):
            n = len(hist)
            return round(sum(fn(h.get(field, 0)) for h in hist) / n, 3) if n > 0 else None

        def _variance(hist, field, fn=float):
            if len(hist) < 2:
                return None
            vals = [fn(h.get(field, 0)) for h in hist]
            mean = sum(vals) / len(vals)
            return round(sum((v - mean) ** 2 for v in vals) / len(vals), 3)

        xg_home_pm   = _avg_field(home_hist, "xG")
        xga_home_pm  = _avg_field(home_hist, "xGA")
        gf_home_pm   = _avg_field(home_hist, "scored", int)
        ga_home_pm   = _avg_field(home_hist, "missed", int)
        xg_away_pm   = _avg_field(away_hist, "xG")
        xga_away_pm  = _avg_field(away_hist, "xGA")
        gf_away_pm   = _avg_field(away_hist, "scored", int)
        ga_away_pm   = _avg_field(away_hist, "missed", int)

        # Variance goals (untuk Negative Binomial overdispersion)
        var_goals_home    = _variance(home_hist, "scored", int)
        var_goals_away    = _variance(away_hist, "scored", int)
        var_goals_overall = _variance(history,   "scored", int)

        # Last 5 venue-specific
        home_l5  = home_hist[-5:] if len(home_hist) >= 5 else home_hist
        away_l5  = away_hist[-5:] if len(away_hist) >= 5 else away_hist
        xg_home_last5  = _avg_field(home_l5, "xG")  if home_l5 else None
        xga_home_last5 = _avg_field(home_l5, "xGA") if home_l5 else None
        xg_away_last5  = _avg_field(away_l5, "xG")  if away_l5 else None
        xga_away_last5 = _avg_field(away_l5, "xGA") if away_l5 else None

        # Wins/Draws/Losses
        wins   = sum(1 for h in history if int(h.get("pts", 0)) == 3)
        draws  = sum(1 for h in history if int(h.get("pts", 0)) == 1)
        losses = sum(1 for h in history if int(h.get("pts", 0)) == 0)

        # PPDA: passes per defensive action (proksi pressing)
        # Understat: ppda = {att: total_passes_allowed, def: total_def_actions}
        ppda_att = sum(int(h.get("ppda", {}).get("att", 0) or 0) for h in history)
        ppda_def = sum(int(h.get("ppda", {}).get("def", 1) or 1) for h in history)
        ppda_val = round(ppda_att / ppda_def, 2) if ppda_def > 0 else None

        results.append({
            "team_name":        team["title"],
            "league":           league_name,
            "season":           season,  # canonical (Understat cover Big 5 + RusPL + Eredivisie)
            "matches_played":   mp,
            "goals_for":        gf,
            "goals_against":    ga,
            "xg":               round(xg, 2),
            "xga":              round(xga, 2),
            "xg_per_match":     round(xg / mp, 3) if mp > 0 else 0,
            "xga_per_match":    round(xga / mp, 3) if mp > 0 else 0,
            "avg_goals_for":    round(gf / mp, 2) if mp > 0 else 0,
            "avg_goals_against":round(ga / mp, 2) if mp > 0 else 0,
            "form":             form_str,
            # Statistik 5 match terakhir
            "xg_last5":         xg_l5,
            "xga_last5":        xga_l5,
            "goals_for_last5":  gf_l5,
            "goals_against_last5": ga_l5,
            # Understat tidak ada possession/shots/corners
            "avg_possession":   None,
            "avg_shots":        None,
            "avg_shots_on_target": None,
            "avg_corners":      None,
            # Venue split stats
            "xg_home_pm":       xg_home_pm,
            "xga_home_pm":      xga_home_pm,
            "gf_home_pm":       gf_home_pm,
            "ga_home_pm":       ga_home_pm,
            "xg_away_pm":       xg_away_pm,
            "xga_away_pm":      xga_away_pm,
            "gf_away_pm":       gf_away_pm,
            "ga_away_pm":       ga_away_pm,
            "xg_home_last5":    xg_home_last5,
            "xga_home_last5":   xga_home_last5,
            "xg_away_last5":    xg_away_last5,
            "xga_away_last5":   xga_away_last5,
            # Exact denominators for immutable canonical split snapshots.
            "_home_matches_played": len(home_hist),
            "_away_matches_played": len(away_hist),
            "_recent_matches_played": len(last5),
            "_home_recent_matches_played": len(home_l5),
            "_away_recent_matches_played": len(away_l5),
            # Variance goals (untuk Negative Binomial)
            "var_goals_home":    var_goals_home,
            "var_goals_away":    var_goals_away,
            "var_goals_overall": var_goals_overall,
            "ppda":             ppda_val,
            # Extra Understat fields (tidak di schema, di-strip saat save ke DB)
            "_wins":            wins,
            "_draws":           draws,
            "_losses":          losses,
        })

    logger.info(f"Understat: {len(results)} tim untuk {league_name}")
    return results


def scrape_recent_matches(league_name: str) -> list[dict]:
    """
    Scrape hasil pertandingan terbaru dari datesData.
    Berguna untuk H2H dan form check.
    Return list of dict: home_team, away_team, home_score, away_score, home_xg, away_xg, date.
    """
    league_code = LEAGUES.get(league_name)
    if not league_code:
        return []

    url = f"https://understat.com/league/{league_code}"
    logger.info(f"Scraping Understat recent matches: {url}")

    data = _get_page_data(url)
    dates_data = data.get("datesData", [])

    results = []
    for match in dates_data:
        if not match.get("isResult"):
            continue
        try:
            match_date = None
            if match.get("datetime"):
                try:
                    match_date = datetime.strptime(match["datetime"], "%Y-%m-%d %H:%M:%S")
                except Exception:
                    pass

            goals = match.get("goals", {})
            xg    = match.get("xG", {})

            results.append({
                "home_team":   match["h"]["title"],
                "away_team":   match["a"]["title"],
                "home_score":  int(goals.get("h", 0)),
                "away_score":  int(goals.get("a", 0)),
                "home_xg":     float(xg.get("h", 0)),
                "away_xg":     float(xg.get("a", 0)),
                "league":      league_name,
                "match_date":  match_date,
            })
        except Exception as e:
            logger.warning(f"Error parsing match: {e}")

    logger.info(f"Understat: {len(results)} hasil match untuk {league_name}")
    return results
