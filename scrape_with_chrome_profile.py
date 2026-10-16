"""
Scrape Sofascore menggunakan Chrome profile nyata pengguna.

RUN:
    1. Tutup semua jendela Chrome.
    2. cd /home/egnooc/Documents/footballTools
       venv/bin/python scrape_with_chrome_profile.py

Script akan membuka Chrome dengan salinan profile Anda, navigate ke halaman tim,
lalu intercept response API (termasuk team statistics).
"""
import json
import logging
import os
import shutil
import sys
import tempfile

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)

CHROME_PATH = shutil.which("google-chrome") or "/usr/bin/google-chrome"
CHROME_PROFILE = os.path.expanduser("~/.config/google-chrome")


def _copy_profile(src: str, dst: str):
    """Copy Chrome profile but skip heavy caches and runtime lock files."""
    ignore = shutil.ignore_patterns(
        "Cache", "Code Cache", "GPUCache", "Service Worker",
        "File System", "blob_storage", "databases", "IndexedDB",
        "Local Storage", "Session Storage", "WebStorage",
        "SingletonCookie", "SingletonLock", "SingletonSocket",
    )
    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)


def main():
    from patchright.sync_api import sync_playwright

    captured: dict[str, dict] = {}

    def on_response(response):
        url = response.url
        if "/api/v1/" in url:
            try:
                status = response.status
                body = response.text()
                captured[url] = {"status": status, "body": body}
                logger.info(f"CAPTURED {status}: {url[:120]}")
            except Exception as e:
                logger.warning(f"Skip response {url}: {e}")

    profile_copy = tempfile.mkdtemp(prefix="chrome_profile_copy_")
    logger.info(f"Copying Chrome profile (excluding caches) to {profile_copy}...")
    _copy_profile(CHROME_PROFILE, profile_copy)
    logger.info("Profile copied.")

    with sync_playwright() as p:
        logger.info("Launching Chrome with copied profile...")
        context = p.chromium.launch_persistent_context(
            profile_copy,
            headless=False,
            executable_path=CHROME_PATH,
            args=[
                "--remote-debugging-port=9222",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-gpu",
                "--disable-software-rasterizer",
            ],
            viewport={"width": 1366, "height": 768},
            timeout=60000,
        )

        page = context.pages[0] if context.pages else context.new_page()
        page.on("response", on_response)

        # Navigate to J1 league page first
        url = "https://www.sofascore.com/tournament/football/japan/j1-league/196"
        logger.info(f"Navigating to {url}")
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        except Exception as e:
            logger.warning(f"page.goto error/timeout: {e}")

        logger.info(f"Title: {page.title()}")
        logger.info(f"URL: {page.url}")

        # Screenshot for debugging
        try:
            page.screenshot(path="/tmp/sofascore_j1.png")
            logger.info("Screenshot saved to /tmp/sofascore_j1.png")
        except Exception as e:
            logger.warning(f"Screenshot failed: {e}")

        # Try to find statistics tab on league page
        for text in ["Statistics", "Stats", "Team stats", "Teams", "Standings"]:
            try:
                el = page.query_selector(f"text={text}")
                if el:
                    logger.info(f"Clicking: {text}")
                    el.click()
                    page.wait_for_timeout(5000)
                    break
            except Exception:
                pass

        # Navigate to a team page and try to capture team stats
        team_url = "https://www.sofascore.com/team/football/kashiwa-reysol/3140"
        logger.info(f"Navigating to team page: {team_url}")
        try:
            page.goto(team_url, wait_until="domcontentloaded", timeout=120_000)
        except Exception as e:
            logger.warning(f"Team page goto error/timeout: {e}")

        logger.info(f"Title: {page.title()}")
        logger.info(f"URL: {page.url}")

        # Screenshot team page
        try:
            page.screenshot(path="/tmp/sofascore_team.png")
            logger.info("Screenshot saved to /tmp/sofascore_team.png")
        except Exception as e:
            logger.warning(f"Screenshot failed: {e}")

        # Try clicking Statistics tab on team page
        for text in ["Statistics", "Stats", "Season stats"]:
            try:
                el = page.query_selector(f"text={text}")
                if el:
                    logger.info(f"Clicking: {text}")
                    el.click()
                    page.wait_for_timeout(5000)
                    break
            except Exception:
                pass

        # Directly fetch team stats endpoint using the browser's session/cookies
        team_stats_url = "https://www.sofascore.com/api/v1/team/3140/unique-tournament/196/season/96370/statistics/overall"
        logger.info(f"Directly fetching {team_stats_url}")
        try:
            result = page.evaluate(
                """async (url) => {
                    const res = await fetch(url, { credentials: 'include' });
                    const text = await res.text();
                    return { status: res.status, body: text };
                }""",
                team_stats_url,
            )
            logger.info(f"Direct team stats status: {result.get('status')}")
            captured[team_stats_url] = {
                "status": result.get("status"),
                "body": result.get("body"),
            }
        except Exception as e:
            logger.warning(f"Direct team stats fetch failed: {e}")

        # Wait a bit more for API calls
        page.wait_for_timeout(10000)
        context.close()

    with open("/tmp/captured_chrome_profile.json", "w") as f:
        json.dump(captured, f, indent=2)

    logger.info(f"Captured {len(captured)} API calls")
    for u in list(captured.keys())[:10]:
        logger.info(f"  - {u}")


if __name__ == "__main__":
    main()
