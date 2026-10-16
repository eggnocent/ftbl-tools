"""
Retry the last 4 failed Tier B leagues (excluding A-League Men) with a fresh browser per league.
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
OUTPUT_DIR = Path("/tmp/tier_b_team_stats_last4")

LAST4_URLS = [
    ("Swiss Super League", "https://www.sofascore.com/id/football/tournament/switzerland/super-league/215#id:96589"),
    ("Israeli Premier League", "https://www.sofascore.com/id/football/tournament/israel/israeli-premier-league/266#id:96740"),
    ("K League 1", "https://www.sofascore.com/id/football/tournament/south-korea/k-league-1/410#id:88606"),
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
    page.goto(url, wait_until="domcontentloaded", timeout=120_000)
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


def scrape_one_league(league_name: str, league_url: str, profile_copy: str) -> dict[int, dict]:
    tid, sid = _extract_tid_sid(league_url)
    logger.info(f"  tid={tid}, sid={sid}")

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

        if not _load(page, league_url):
            context.close()
            raise RuntimeError("Could not load league page")

        _click_tab(page, "Klasemen")
        _click_tab(page, "Standings")

        standings_url = f"https://www.sofascore.com/api/v1/unique-tournament/{tid}/season/{sid}/standings/total"
        try:
            with page.expect_response(standings_url, timeout=30_000) as response_info:
                pass
            data = json.loads(response_info.value.text())
        except Exception:
            _click_tab(page, "Klasemen")
            with page.expect_response(standings_url, timeout=30_000) as response_info:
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

        results: dict[int, dict] = {}
        failed: list[int] = []
        for team_id, slug in teams.items():
            team_url = f"https://www.sofascore.com/id/football/team/{slug}/{team_id}#tab:statistics"
            if not _load(page, team_url):
                failed.append(team_id)
                continue
            if not _tab_exists(page, "Statistik"):
                logger.warning(f"    No Statistik tab for team {team_id}, skipping")
                continue
            stats_url = f"https://www.sofascore.com/api/v1/team/{team_id}/unique-tournament/{tid}/season/{sid}/statistics/overall"
            try:
                with page.expect_response(stats_url, timeout=10_000) as response_info:
                    _click_tab(page, "Statistik")
                response = response_info.value
                if response.status == 200:
                    results[team_id] = json.loads(response.text()).get("statistics")
                    logger.info(f"    Captured team {team_id}")
                else:
                    failed.append(team_id)
            except Exception as e:
                logger.warning(f"    Failed team {team_id}: {e}")
                failed.append(team_id)

        for team_id in failed:
            slug = teams[team_id]
            team_url = f"https://www.sofascore.com/id/football/team/{slug}/{team_id}#tab:statistics"
            if not _load(page, team_url):
                continue
            if not _tab_exists(page, "Statistik"):
                continue
            stats_url = f"https://www.sofascore.com/api/v1/team/{team_id}/unique-tournament/{tid}/season/{sid}/statistics/overall"
            try:
                with page.expect_response(stats_url, timeout=10_000) as response_info:
                    _click_tab(page, "Statistik")
                response = response_info.value
                if response.status == 200:
                    results[team_id] = json.loads(response.text()).get("statistics")
                    logger.info(f"    Captured team {team_id} on retry")
            except Exception:
                pass

        context.close()

    return results


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    profile_copy = tempfile.mkdtemp(prefix="chrome_profile_copy_")
    _copy_profile(CHROME_PROFILE, profile_copy)

    summary: dict[str, dict] = {}
    for league_name, league_url in LAST4_URLS:
        logger.info(f"\n=== {league_name} ===")
        try:
            results = scrape_one_league(league_name, league_url, profile_copy)
            output_path = OUTPUT_DIR / f"{league_name.replace(' ', '_').replace('/', '_')}.json"
            output_path.write_text(json.dumps(results, indent=2, default=str))
            summary[league_name] = {"teams": len(results), "path": str(output_path)}
            logger.info(f"  Saved {len(results)} teams to {output_path}")
        except Exception as e:
            logger.error(f"  Failed {league_name}: {e}")
            summary[league_name] = {"teams": 0, "error": str(e)}

    summary_path = OUTPUT_DIR / "summary_last4.json"
    summary_path.write_text(json.dumps(summary, indent=2, default=str))
    logger.info(f"\nSummary saved to {summary_path}")


if __name__ == "__main__":
    main()
