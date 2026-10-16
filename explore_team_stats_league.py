"""
Explore Sofascore league statistics tab using Chrome profile.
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
                captured[url] = {"status": response.status, "body": response.text()}
                logger.info(f"CAPTURED {response.status}: {url[:120]}")
            except Exception as e:
                logger.warning(f"Skip response {url}: {e}")

    profile_copy = tempfile.mkdtemp(prefix="chrome_profile_copy_")
    logger.info(f"Copying Chrome profile to {profile_copy}...")
    _copy_profile(CHROME_PROFILE, profile_copy)
    logger.info("Profile copied.")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            profile_copy,
            headless=False,
            executable_path=CHROME_PATH,
            args=["--remote-debugging-port=9222", "--no-first-run", "--no-default-browser-check", "--disable-gpu"],
            viewport={"width": 1366, "height": 768},
            timeout=60000,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.on("response", on_response)

        url = "https://www.sofascore.com/tournament/football/japan/j1-league/196"
        logger.info(f"Navigating to {url}")
        page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        logger.info(f"Title: {page.title()} | URL: {page.url}")

        # Try multiple selectors for Statistics tab
        selectors = [
            "text=Statistics",
            "text=Stats",
            "text=Team stats",
            "button:has-text('Statistics')",
            "a:has-text('Statistics')",
            "[data-tabid='statistics']",
        ]
        for sel in selectors:
            try:
                el = page.query_selector(sel)
                if el:
                    logger.info(f"Clicking {sel}")
                    el.click()
                    page.wait_for_timeout(5000)
                    break
            except Exception as e:
                logger.warning(f"{sel} failed: {e}")

        # Direct fetch of league statistics endpoints
        endpoints = [
            "https://www.sofascore.com/api/v1/unique-tournament/196/season/96370/team-statistics/types",
            "https://www.sofascore.com/api/v1/unique-tournament/196/season/96370/team-statistics/overall",
            "https://www.sofascore.com/api/v1/unique-tournament/196/season/96370/statistics?type=team",
            "https://www.sofascore.com/api/v1/unique-tournament/196/season/96370/statistics/info",
        ]
        for ep in endpoints:
            try:
                result = page.evaluate(
                    """async (url) => {
                        const res = await fetch(url, { credentials: 'include' });
                        const text = await res.text();
                        return { status: res.status, body: text };
                    }""",
                    ep,
                )
                captured[ep] = result
                logger.info(f"DIRECT {result.get('status')}: {ep}")
            except Exception as e:
                logger.warning(f"Direct fetch failed {ep}: {e}")

        page.wait_for_timeout(10000)
        context.close()

    with open("/tmp/captured_league_stats.json", "w") as f:
        json.dump(captured, f, indent=2)

    logger.info(f"Captured {len(captured)} responses")


if __name__ == "__main__":
    main()
