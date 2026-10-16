"""
Scrape per-team season statistics from Sofascore using a real Chrome profile.
Intercepts the internal API call:
  /api/v1/team/{team_id}/unique-tournament/{tid}/season/{sid}/statistics/overall
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)

CHROME_PATH = shutil.which("google-chrome") or "/usr/bin/google-chrome"
CHROME_PROFILE = os.path.expanduser("~/.config/google-chrome")


def _copy_profile(src: str, dst: str) -> None:
    ignore = shutil.ignore_patterns(
        "Cache", "Code Cache", "GPUCache", "Service Worker",
        "File System", "blob_storage", "databases", "IndexedDB",
        "Local Storage", "Session Storage", "WebStorage",
        "SingletonCookie", "SingletonLock", "SingletonSocket",
    )
    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)


def _on_captcha(page, timeout: int = 60_000) -> bool:
    """Try to get past the Cloudflare challenge page."""
    import time
    import random
    start = time.time()
    while time.time() - start < timeout / 1000:
        try:
            # Try clickable iframe/checkbox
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
                            logger.info("  Clicked Cloudflare iframe")
                except Exception:
                    pass

            for sel in ["input[type='checkbox']", ".cf-turnstile", "#cf-turnstile", "[data-sitekey]"]:
                el = page.query_selector(sel)
                if el:
                    el.click()

            # Fallback: click center of page
            viewport = page.viewport_size
            if viewport:
                page.mouse.click(viewport["width"] / 2, viewport["height"] / 2)

            # Wait and see if we are still on captcha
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


class SofascoreTeamStatsScraper:
    def __init__(self):
        self.profile_copy = tempfile.mkdtemp(prefix="chrome_profile_copy_")
        _copy_profile(CHROME_PROFILE, self.profile_copy)
        self.context = None
        self.page = None

    def __enter__(self):
        from patchright.sync_api import sync_playwright
        self._playwright = sync_playwright().__enter__()
        self.context = self._playwright.chromium.launch_persistent_context(
            self.profile_copy,
            headless=False,
            executable_path=CHROME_PATH,
            args=[
                "--remote-debugging-port=9222",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-gpu",
            ],
            viewport={"width": 1366, "height": 768},
            timeout=60_000,
        )
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        return self

    def __exit__(self, *args):
        try:
            self.context.close()
        except Exception:
            pass
        try:
            self._playwright.stop()
        except Exception:
            pass
        return False

    def _load(self, url: str) -> bool:
        self.page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        if "captcha" in self.page.url.lower():
            logger.info("  Captcha detected, trying bypass...")
            if not _on_captcha(self.page):
                return False
            self.page.wait_for_timeout(5_000)
        return "captcha" not in self.page.url.lower()

    def get_team_ids(self, tid: int, sid: int) -> dict[int, str]:
        # Open a team page first to establish a valid session
        self._load("https://www.sofascore.com/id/football/team/kashiwa-reysol/3140#tab:statistics")

        # Now open league page
        league_url = f"https://www.sofascore.com/id/football/tournament/japan/j1-league/{tid}#id:{sid}"
        logger.info(f"Opening league page: {league_url}")
        self._load(league_url)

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
        logger.info(f"Found {len(teams)} teams in league standings")
        return teams

    def scrape_team(self, team_id: int, slug: str, tid: int, sid: int) -> dict | None:
        url = f"https://www.sofascore.com/id/football/team/{slug}/{team_id}#tab:statistics"
        logger.info(f"  Navigating to {url}")
        if not self._load(url):
            logger.error(f"  Could not load team {team_id}")
            return None

        stats_url = f"https://www.sofascore.com/api/v1/team/{team_id}/unique-tournament/{tid}/season/{sid}/statistics/overall"
        try:
            with self.page.expect_response(stats_url, timeout=30_000) as response_info:
                _click_tab(self.page, "Statistik")
            response = response_info.value
            if response.status != 200:
                logger.warning(f"  Stats API returned {response.status}")
                return None
            return json.loads(response.text()).get("statistics")
        except Exception as e:
            logger.error(f"  Failed to capture stats for team {team_id}: {e}")
            return None

    def scrape_league(self, tid: int, sid: int) -> dict[int, dict]:
        teams = self.get_team_ids(tid, sid)
        results: dict[int, dict] = {}
        failed: list[int] = []
        for team_id, slug in teams.items():
            stats = self.scrape_team(team_id, slug, tid, sid)
            if stats:
                results[team_id] = stats
                logger.info(f"  Captured stats for team {team_id} ({slug})")
            else:
                failed.append(team_id)
        # Retry once
        for team_id in failed:
            slug = teams[team_id]
            logger.info(f"  Retrying team {team_id} ({slug})")
            stats = self.scrape_team(team_id, slug, tid, sid)
            if stats:
                results[team_id] = stats
                logger.info(f"  Captured stats for team {team_id} ({slug}) on retry")
        return results


def main():
    parser = argparse.ArgumentParser(description="Scrape Sofascore team stats via browser")
    parser.add_argument("--tournament", type=int, required=True, help="Tournament ID")
    parser.add_argument("--season", type=int, required=True, help="Season ID")
    parser.add_argument("--output", type=str, default="/tmp/sofascore_team_stats.json")
    args = parser.parse_args()

    with SofascoreTeamStatsScraper() as scraper:
        results = scraper.scrape_league(args.tournament, args.season)

    output_path = Path(args.output)
    output_path.write_text(json.dumps(results, indent=2, default=str))
    logger.info(f"Saved {len(results)} team stats to {output_path}")


if __name__ == "__main__":
    main()
