"""
Scrape all Tier B leagues in ONE continuous browser session.
CF challenge should only happen at the beginning; subsequent navigations reuse the session.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from patchright.sync_api import sync_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)

CHROME_PATH = shutil.which("google-chrome") or "/usr/bin/google-chrome"
CHROME_PROFILE = os.path.expanduser("~/.config/google-chrome")
OUTPUT_DIR = Path("/tmp/tier_b_team_stats_batch")
SKIPPED_LEAGUES = {"A-League Men": "season belum tersedia"}

# User-provided league page URLs
TIER_B_URLS = [
    ("Liga Profesional", "https://www.sofascore.com/id/football/tournament/argentina/liga-profesional-de-futbol/155#id:87913"),
    ("A-League Men", "https://www.sofascore.com/id/football/tournament/australia/a-league-men/136#id:98511"),
    ("Austrian Bundesliga", "https://www.sofascore.com/id/football/tournament/austria/bundesliga/45#id:97043"),
    ("Brasileirão Série B", "https://www.sofascore.com/id/football/tournament/brazil/brasileirao-serie-b/390#id:89840"),
    ("Chilean Primera División", "https://www.sofascore.com/id/football/tournament/chile/primera-division/11653#id:88493"),
    ("Chinese Super League", "https://www.sofascore.com/id/football/tournament/china/cfa-super-league/649#id:90049"),
    ("Liga BetPlay", "https://www.sofascore.com/id/football/tournament/colombia/primera-a-apertura/11539#id:88503"),
    ("HNL", "https://www.sofascore.com/id/football/tournament/croatia/hnl/170#id:95727"),
    ("Fortuna Liga", "https://www.sofascore.com/id/football/tournament/czech-republic/1-liga/172#id:96966"),
    ("Danish Superliga", "https://www.sofascore.com/id/football/tournament/denmark/superliga/39#id:95785"),
    ("LigaPro Ecuador", "https://www.sofascore.com/id/football/tournament/ecuador/ligapro-serie-a/240#id:89674"),
    ("Egyptian Premier League", "https://www.sofascore.com/id/football/tournament/egypt/premier-league/808#id:100148"),
    ("Ligue 2", "https://www.sofascore.com/id/football/tournament/france/ligue-2/182#id:96109"),
    ("Swiss Super League", "https://www.sofascore.com/id/football/tournament/switzerland/super-league/215#id:96589"),
    ("Israeli Premier League", "https://www.sofascore.com/id/football/tournament/israel/israeli-premier-league/266#id:96740"),
    ("Serie B", "https://www.sofascore.com/id/football/tournament/italy/serie-b/53#id:99067"),
    ("K League 1", "https://www.sofascore.com/id/football/tournament/south-korea/k-league-1/410#id:88606"),
    ("Eerste Divisie", "https://www.sofascore.com/id/football/tournament/netherlands/eerste-divisie/131#id:96187"),
    ("Eliteserien", "https://www.sofascore.com/id/football/tournament/norway/eliteserien/20#id:87809"),
    ("Liga 1 Peru", "https://www.sofascore.com/id/football/tournament/peru/liga-1/406#id:88529"),
    ("Ekstraklasa", "https://www.sofascore.com/id/football/tournament/poland/ekstraklasa/202#id:96144"),
    ("Qatar Stars League", "https://www.sofascore.com/id/football/tournament/qatar/stars-league/825#id:98742"),
    ("Romanian Superliga", "https://www.sofascore.com/id/football/tournament/romania/superliga/152#id:97124"),
    ("Saudi Pro League", "https://www.sofascore.com/id/football/tournament/saudi-arabia/saudi-pro-league/955#id:99275"),
    ("Allsvenskan", "https://www.sofascore.com/id/football/tournament/sweden/allsvenskan/40#id:87925"),
    ("Thai League 1", "https://www.sofascore.com/id/football/tournament/thailand/thai-league-1/1032#id:98668"),
]


def _copy_profile(src: str, dst: str) -> None:
    ignore = shutil.ignore_patterns(
        "Cache", "Code Cache", "GPUCache", "Service Worker",
        "File System", "blob_storage", "databases", "IndexedDB",
        "Local Storage", "Session Storage", "WebStorage",
        "SingletonCookie", "SingletonLock", "SingletonSocket",
    )
    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)


def _click_challenge(page, timeout: int = 60_000) -> bool:
    import random
    start = time.time()
    while time.time() - start < timeout / 1000:
        try:
            iframes = page.query_selector_all("iframe")
            for iframe in iframes:
                try:
                    src = iframe.get_attribute("src") or ""
                    if "challenges.cloudflare" in src or "turnstile" in src:
                        box = iframe.bounding_box()
                        if box:
                            cx = box["x"] + box["width"] / 2
                            cy = box["y"] + box["height"] / 2
                            page.mouse.move(cx + random.randint(-3, 3), cy + random.randint(-3, 3))
                            page.wait_for_timeout(200)
                            page.mouse.click(cx, cy)
                            logger.info("      Clicked iframe")
                except Exception:
                    pass
            viewport = page.viewport_size
            if viewport:
                page.mouse.click(viewport["width"] / 2, viewport["height"] / 2)
            page.wait_for_timeout(3000)
            if "captcha" not in page.url.lower():
                return True
        except Exception:
            pass
        page.wait_for_timeout(2000)
    return "captcha" not in page.url.lower()


def _load(page, url: str) -> bool:
    for attempt in range(1, 4):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=120_000)
            break
        except Exception as error:
            logger.warning("    Navigation %s/3 failed: %s", attempt, error)
            page.wait_for_timeout(5_000)
    else:
        return False
    # Wait for any redirect/captcha to settle
    page.wait_for_timeout(2_000)
    if "captcha" in page.url.lower():
        logger.info("    Captcha detected, trying bypass...")
        if not _click_challenge(page):
            return False
        page.wait_for_timeout(5_000)
    return "captcha" not in page.url.lower()


def _tab_exists(page, label: str) -> bool:
    try:
        for sel in [f"[role='tab']:has-text('{label}')", f"button:has-text('{label}')", f"a:has-text('{label}')"]:
            if page.query_selector(sel):
                return True
        exists = page.evaluate(
            """(label) => {
                const tabs = Array.from(document.querySelectorAll('[role="tab"], button, a'));
                return tabs.some(e => e.textContent.trim() === label);
            }""",
            label,
        )
        return bool(exists)
    except Exception:
        return False

def _click_tab(page, label: str, timeout: int = 20_000) -> bool:
    start = time.time()
    while time.time() - start < timeout / 1000:
        try:
            el = page.query_selector(f"[role='tab']:has-text('{label}')")
            if el:
                el.click()
                return True
            for sel in [f"button:has-text('{label}')", f"a:has-text('{label}')", f"text={label}"]:
                el = page.query_selector(sel)
                if el:
                    el.click()
                    return True
            page.evaluate(
                """(label) => {
                    const tabs = Array.from(document.querySelectorAll('[role="tab"], button, a'));
                    const el = tabs.find(e => e.textContent.trim() === label);
                    if (el) { el.click(); return true; }
                    return false;
                }""",
                label,
            )
        except Exception:
            pass
        page.wait_for_timeout(500)
    return False


def _extract_tid_sid(url: str) -> tuple[int, int]:
    parts = url.split("/")
    tid = int(parts[-1].split("#")[0])
    sid = int(url.split("#id:")[-1].split("?")[0].split("&")[0])
    return tid, sid


def _fetch_api_json(page, url: str, attempts: int = 3) -> dict | None:
    """Fetch one SofaScore API response through the already-verified Chrome page."""
    for attempt in range(1, attempts + 1):
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            if response is not None and response.status == 404:
                return None
            if response is None or response.status != 200:
                raise RuntimeError(f"HTTP {response.status if response else 'no response'}")
            return json.loads(response.text())
        except Exception as error:
            logger.warning("    API request %s/%s failed: %s", attempt, attempts, error)
            page.wait_for_timeout(2_000)
    return None


def scrape_league(page, league_url: str) -> dict[int, dict]:
    tid, sid = _extract_tid_sid(league_url)
    logger.info(f"  tid={tid}, sid={sid}")

    if not _load(page, league_url):
        raise RuntimeError("Could not load league page")

    standings_url = f"https://www.sofascore.com/api/v1/unique-tournament/{tid}/season/{sid}/standings/total"
    data = _fetch_api_json(page, standings_url)
    if not data:
        raise RuntimeError("Could not load standings")

    teams: set[int] = set()
    for group in data.get("standings", []):
        for row in group.get("rows", []):
            team = row.get("team", {})
            team_id = team.get("id")
            if team_id:
                teams.add(int(team_id))
    logger.info(f"    Found {len(teams)} teams")

    results: dict[int, dict] = {}
    for number, team_id in enumerate(sorted(teams), start=1):
        stats_url = f"https://www.sofascore.com/api/v1/team/{team_id}/unique-tournament/{tid}/season/{sid}/statistics/overall"
        payload = _fetch_api_json(page, stats_url)
        statistics = payload.get("statistics") if payload else None
        if statistics:
            results[team_id] = statistics
            logger.info(f"    Captured {number}/{len(teams)} (team {team_id})")
        else:
            logger.info(f"    Statistics unavailable for team {team_id}")
        page.wait_for_timeout(400)

    return results


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    profile_copy = tempfile.mkdtemp(prefix="chrome_profile_copy_")
    _copy_profile(CHROME_PROFILE, profile_copy)

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            profile_copy,
            headless=False,
            executable_path=CHROME_PATH,
            args=["--remote-debugging-port=9222", "--no-first-run", "--no-default-browser-check", "--disable-gpu"],
            viewport={"width": 1366, "height": 768},
            timeout=60_000,
        )
        page = context.pages[0] if context.pages else context.new_page()

        summary: dict[str, dict] = {}
        for league_name, league_url in TIER_B_URLS:
            logger.info(f"\n=== {league_name} ===")
            if league_name in SKIPPED_LEAGUES:
                summary[league_name] = {"teams": 0, "status": "skipped", "reason": SKIPPED_LEAGUES[league_name]}
                logger.info("  Skipped: %s", SKIPPED_LEAGUES[league_name])
                continue
            try:
                results = scrape_league(page, league_url)
                output_path = OUTPUT_DIR / f"{league_name.replace(' ', '_').replace('/', '_')}.json"
                output_path.write_text(json.dumps(results, indent=2, default=str))
                summary[league_name] = {"teams": len(results), "status": "success", "path": str(output_path)}
                logger.info(f"  Saved {len(results)} teams to {output_path}")
            except Exception as e:
                logger.error(f"  Failed {league_name}: {e}")
                summary[league_name] = {"teams": 0, "status": "failed", "error": str(e)}

        summary_path = OUTPUT_DIR / "summary_batch.json"
        summary_path.write_text(json.dumps(summary, indent=2, default=str))
        logger.info(f"\nSummary saved to {summary_path}")
        context.close()


if __name__ == "__main__":
    main()
