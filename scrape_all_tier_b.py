"""
Scrape Sofascore team stats for ALL Tier B leagues sequentially.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/home/egnooc/Documents/footballTools")

from backend.scraper.espn import TIER_B_LEAGUES
from backend.scraper.sofascore import LEAGUES as SOFASCORE_LEAGUES

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)

CHROME_PATH = shutil.which("google-chrome") or "/usr/bin/google-chrome"
CHROME_PROFILE = os.path.expanduser("~/.config/google-chrome")
OUTPUT_DIR = Path("/tmp/tier_b_team_stats")


def _copy_profile(src: str, dst: str) -> None:
    ignore = shutil.ignore_patterns(
        "Cache", "Code Cache", "GPUCache", "Service Worker",
        "File System", "blob_storage", "databases", "IndexedDB",
        "Local Storage", "Session Storage", "WebStorage",
        "SingletonCookie", "SingletonLock", "SingletonSocket",
    )
    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)


def _on_captcha(page, timeout: int = 60_000) -> bool:
    import time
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
                            logger.info("    Clicked Cloudflare iframe")
                except Exception:
                    pass

            for sel in ["input[type='checkbox']", ".cf-turnstile", "#cf-turnstile", "[data-sitekey]"]:
                el = page.query_selector(sel)
                if el:
                    el.click()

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


def _click_tab(page, label: str, timeout: int = 20_000) -> bool:
    import time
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


class TierBScraper:
    def __init__(self):
        self.profile_copy = tempfile.mkdtemp(prefix="chrome_profile_copy_")
        _copy_profile(CHROME_PROFILE, self.profile_copy)
        self.context = None
        self.page = None
        self._playwright = None

    def start(self):
        from patchright.sync_api import sync_playwright
        self._playwright = sync_playwright().__enter__()
        self.context = self._playwright.chromium.launch_persistent_context(
            self.profile_copy,
            headless=False,
            executable_path=CHROME_PATH,
            args=["--remote-debugging-port=9222", "--no-first-run", "--no-default-browser-check", "--disable-gpu"],
            viewport={"width": 1366, "height": 768},
            timeout=60_000,
        )
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()

    def stop(self):
        try:
            self.context.close()
        except Exception:
            pass
        try:
            self._playwright.stop()
        except Exception:
            pass

    def _load(self, url: str) -> bool:
        self.page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        if "captcha" in self.page.url.lower():
            logger.info("    Captcha detected, trying bypass...")
            if not _on_captcha(self.page):
                return False
            self.page.wait_for_timeout(5_000)
        return "captcha" not in self.page.url.lower()

    def _discover_season(self, tid: int) -> int | None:
        url = f"https://www.sofascore.com/api/v1/unique-tournament/{tid}/seasons"
        logger.info(f"  Discovering season for tournament {tid} via {url}")
        try:
            with self.page.expect_response(url, timeout=30_000) as response_info:
                self.page.goto(url, wait_until="domcontentloaded", timeout=120_000)
            response = response_info.value
            text = response.text()
            logger.info(f"    Response status: {response.status}, length: {len(text)}")
            data = json.loads(text)
            seasons = data.get("seasons", [])
            logger.info(f"    Found {len(seasons)} seasons")
            if not seasons:
                return None
            # Pick the latest season by year/name
            latest = seasons[-1]
            return int(latest["id"])
        except Exception as e:
            logger.error(f"    Failed to discover season: {e}")
            return None

    def _get_team_ids(self, tid: int, sid: int) -> dict[int, str]:
        url = f"https://www.sofascore.com/id/football/unique-tournament/{tid}#id:{sid}"
        self._load(url)
        _click_tab(self.page, "Klasemen")
        _click_tab(self.page, "Standings")

        standings_url = f"https://www.sofascore.com/api/v1/unique-tournament/{tid}/season/{sid}/standings/total"
        try:
            with self.page.expect_response(standings_url, timeout=30_000) as response_info:
                pass
            data = json.loads(response_info.value.text())
        except Exception:
            _click_tab(self.page, "Klasemen")
            with self.page.expect_response(standings_url, timeout=30_000) as response_info:
                pass
            data = json.loads(response_info.value.text())

        teams: dict[int, str] = {}
        for group in data.get("standings", []):
            for row in group.get("rows", []):
                team = row.get("team", {})
                team_id = team.get("id")
                slug = team.get("slug")
                if team_id and slug:
                    teams[int(team_id)] = slug
        logger.info(f"    Found {len(teams)} teams")
        return teams

    def _scrape_team(self, team_id: int, slug: str, tid: int, sid: int) -> dict | None:
        url = f"https://www.sofascore.com/id/football/team/{slug}/{team_id}#tab:statistics"
        if not self._load(url):
            return None

        stats_url = f"https://www.sofascore.com/api/v1/team/{team_id}/unique-tournament/{tid}/season/{sid}/statistics/overall"
        try:
            with self.page.expect_response(stats_url, timeout=30_000) as response_info:
                _click_tab(self.page, "Statistik")
            response = response_info.value
            if response.status != 200:
                logger.warning(f"      Stats API returned {response.status}")
                return None
            return json.loads(response.text()).get("statistics")
        except Exception as e:
            logger.error(f"      Failed to capture stats for team {team_id}: {e}")
            return None

    def scrape_league(self, tid: int, league_name: str) -> dict[int, dict]:
        sid = self._discover_season(tid)
        if sid is None:
            logger.error(f"  Could not discover season for {league_name}")
            return {}
        logger.info(f"  Season ID for {league_name}: {sid}")

        teams = self._get_team_ids(tid, sid)
        results: dict[int, dict] = {}
        failed: list[int] = []
        for team_id, slug in teams.items():
            stats = self._scrape_team(team_id, slug, tid, sid)
            if stats:
                results[team_id] = stats
                logger.info(f"    Captured team {team_id}")
            else:
                failed.append(team_id)
        for team_id in failed:
            slug = teams[team_id]
            stats = self._scrape_team(team_id, slug, tid, sid)
            if stats:
                results[team_id] = stats
                logger.info(f"    Captured team {team_id} on retry")
        return results


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    scraper = TierBScraper()
    scraper.start()

    summary: dict[str, dict] = {}
    for league in TIER_B_LEAGUES:
        tid = SOFASCORE_LEAGUES.get(league)
        if not tid:
            logger.warning(f"No Sofascore ID for {league}")
            continue
        logger.info(f"\n=== {league} (tid={tid}) ===")
        try:
            results = scraper.scrape_league(tid, league)
            output_path = OUTPUT_DIR / f"{league.replace(' ', '_').replace('/', '_')}.json"
            output_path.write_text(json.dumps(results, indent=2, default=str))
            summary[league] = {"teams": len(results), "path": str(output_path)}
            logger.info(f"  Saved {len(results)} teams to {output_path}")
        except Exception as e:
            logger.error(f"  Failed to scrape {league}: {e}")
            summary[league] = {"teams": 0, "error": str(e)}

    summary_path = OUTPUT_DIR / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, default=str))
    logger.info(f"\nSummary saved to {summary_path}")
    scraper.stop()


if __name__ == "__main__":
    main()
