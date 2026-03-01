import requests
import pandas as pd
from bs4 import BeautifulSoup
from datetime import datetime
import time
import logging

logger = logging.getLogger(__name__)

# FBref league IDs
LEAGUES = {
    "Premier League": {"id": "9",     "slug": "Premier-League"},
    "La Liga":        {"id": "12",    "slug": "La-Liga"},
    "Serie A":        {"id": "11",    "slug": "Serie-A"},
    "Bundesliga":     {"id": "20",    "slug": "Bundesliga"},
    "Ligue 1":        {"id": "13",    "slug": "Ligue-1"},
    "Liga 1":         {"id": "idn.1", "slug": "Liga-1"},
    "Liga 2":         {"id": "idn.2", "slug": "Liga-2"},
}

BASE_URL = "https://fbref.com"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Referer": "https://fbref.com/",
}


def _get(url: str, retries: int = 3) -> requests.Response | None:
    for attempt in range(retries):
        try:
            response = requests.get(url, headers=HEADERS, timeout=15)
            response.raise_for_status()
            return response
        except requests.RequestException as e:
            logger.warning(f"Attempt {attempt + 1} failed for {url}: {e}")
            if attempt < retries - 1:
                time.sleep(3 * (attempt + 1))
    return None


def scrape_team_stats(league_name: str) -> list[dict]:
    """
    Scrape squad standard stats dari FBref untuk satu liga.
    Return list of dict berisi statistik per tim.
    """
    league = LEAGUES.get(league_name)
    if not league:
        logger.error(f"League '{league_name}' not found")
        return []

    url = f"{BASE_URL}/en/comps/{league['id']}/stats/{league['slug']}-Stats"
    logger.info(f"Scraping team stats: {url}")

    response = _get(url)
    if not response:
        return []

    try:
        # FBref punya beberapa tabel, ambil tabel "Squad Standard Stats"
        tables = pd.read_html(response.text, attrs={"id": f"stats_squads_standard_for"})
        df = tables[0]

        # Flatten multi-level columns jika ada
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [
                f"{a}_{b}" if b and b != "Unnamed" else a
                for a, b in df.columns
            ]

        results = []
        for _, row in df.iterrows():
            squad = str(row.get("Squad", "")).strip()
            if not squad or squad == "nan" or squad == "Squad":
                continue

            mp = _safe_int(row.get("MP") or row.get("Playing Time_MP"))
            gf = _safe_int(row.get("Gls") or row.get("Performance_Gls"))
            ga = _safe_int(row.get("GA") or row.get("Performance_GA"))
            xg_val = _safe_float(row.get("xG") or row.get("Expected_xG"))
            xga_val = _safe_float(row.get("xGA") or row.get("Expected_xGA"))

            results.append({
                "team_name": squad,
                "league": league_name,
                "league_id": league["id"],
                "season": _get_current_season(),
                "matches_played": mp,
                "goals_for": gf,
                "goals_against": ga,
                "xg": xg_val,
                "xga": xga_val,
                "xg_per_match": round(xg_val / mp, 2) if xg_val and mp else None,
                "xga_per_match": round(xga_val / mp, 2) if xga_val and mp else None,
                "avg_goals_for": round(gf / mp, 2) if gf and mp else None,
                "avg_goals_against": round(ga / mp, 2) if ga and mp else None,
            })

        logger.info(f"Scraped {len(results)} teams from {league_name}")
        return results

    except Exception as e:
        logger.error(f"Error parsing team stats for {league_name}: {e}")
        return []


def scrape_fixtures(league_name: str) -> list[dict]:
    """
    Scrape jadwal pertandingan dari FBref.
    Return list of dict berisi upcoming & recent matches.
    """
    league = LEAGUES.get(league_name)
    if not league:
        logger.error(f"League '{league_name}' not found")
        return []

    url = f"{BASE_URL}/en/comps/{league['id']}/schedule/{league['slug']}-Scores-and-Fixtures"
    logger.info(f"Scraping fixtures: {url}")

    response = _get(url)
    if not response:
        return []

    try:
        tables = pd.read_html(response.text)
        df = tables[0]

        # Flatten multi-level columns
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [
                f"{a}_{b}" if b and "Unnamed" not in str(b) else a
                for a, b in df.columns
            ]

        results = []
        for _, row in df.iterrows():
            home = str(row.get("Home", "")).strip()
            away = str(row.get("Away", "")).strip()
            date_str = str(row.get("Date", "")).strip()

            if not home or not away or home == "nan" or away == "nan":
                continue
            if home == "Home" or away == "Away":
                continue

            match_date = _parse_date(date_str)
            score = str(row.get("Score", "")).strip()
            home_score, away_score, status = _parse_score(score)

            # Ambil match_id dari FBref jika ada (untuk link ke match report)
            fbref_id = str(row.get("Match Report", "")).strip()
            if fbref_id == "nan":
                fbref_id = None

            results.append({
                "home_team": home,
                "away_team": away,
                "match_date": match_date,
                "league": league_name,
                "league_id": league["id"],
                "season": _get_current_season(),
                "status": status,
                "home_score": home_score,
                "away_score": away_score,
                "fbref_id": fbref_id,
            })

        logger.info(f"Scraped {len(results)} fixtures from {league_name}")
        return results

    except Exception as e:
        logger.error(f"Error parsing fixtures for {league_name}: {e}")
        return []


def scrape_head_to_head(home_team: str, away_team: str, league_name: str) -> list[dict]:
    """
    Scrape head-to-head history antara dua tim dari FBref.
    Mencari dari halaman squad kedua tim.
    """
    league = LEAGUES.get(league_name)
    if not league:
        return []

    # Cari team page dari fixtures page
    url = f"{BASE_URL}/en/comps/{league['id']}/schedule/{league['slug']}-Scores-and-Fixtures"
    response = _get(url)
    if not response:
        return []

    soup = BeautifulSoup(response.text, "lxml")
    h2h = []

    try:
        table = soup.find("table")
        if not table:
            return []

        rows = table.find_all("tr")
        for row in rows:
            cells = row.find_all(["td", "th"])
            if len(cells) < 5:
                continue

            texts = [c.get_text(strip=True) for c in cells]

            # Cari baris yang mengandung kedua tim
            row_text = " ".join(texts)
            if home_team in row_text and away_team in row_text:
                score_cell = row.find("td", {"data-stat": "score"})
                date_cell = row.find("td", {"data-stat": "date"})
                home_cell = row.find("td", {"data-stat": "home_team"})
                away_cell = row.find("td", {"data-stat": "away_team"})

                if not all([score_cell, date_cell, home_cell, away_cell]):
                    continue

                score_text = score_cell.get_text(strip=True)
                h_score, a_score, _ = _parse_score(score_text)

                if h_score is None:
                    continue

                h2h.append({
                    "home_team": home_cell.get_text(strip=True),
                    "away_team": away_cell.get_text(strip=True),
                    "match_date": _parse_date(date_cell.get_text(strip=True)),
                    "home_score": h_score,
                    "away_score": a_score,
                    "competition": league_name,
                    "season": _get_current_season(),
                })

    except Exception as e:
        logger.error(f"Error scraping H2H for {home_team} vs {away_team}: {e}")

    return h2h


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _parse_score(score: str) -> tuple[int | None, int | None, str]:
    """Parse skor 'X–Y' atau 'X-Y', return (home, away, status)."""
    if not score or score in ("nan", "", "–", "-"):
        return None, None, "scheduled"

    for sep in ["–", "-", ":"]:
        if sep in score:
            parts = score.split(sep)
            if len(parts) == 2:
                try:
                    return int(parts[0].strip()), int(parts[1].strip()), "finished"
                except ValueError:
                    pass

    return None, None, "scheduled"


def _parse_date(date_str: str) -> datetime | None:
    for fmt in ["%Y-%m-%d", "%d/%m/%Y", "%B %d, %Y"]:
        try:
            return datetime.strptime(date_str.strip(), fmt)
        except ValueError:
            continue
    return None


def _get_current_season() -> str:
    now = datetime.utcnow()
    if now.month >= 7:
        return f"{now.year}-{now.year + 1}"
    return f"{now.year - 1}-{now.year}"


def _safe_int(val) -> int | None:
    try:
        return int(float(str(val)))
    except (ValueError, TypeError):
        return None


def _safe_float(val) -> float | None:
    try:
        return float(str(val))
    except (ValueError, TypeError):
        return None
