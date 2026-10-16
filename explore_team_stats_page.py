"""
Scrape Sofascore team statistics by navigating to team page and clicking Statistics tab.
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


def main(team_id: int):
    from patchright.sync_api import sync_playwright

    captured: dict[str, dict] = {}

    def on_response(response):
        url = response.url
        if "/api/v1/" in url and ("team-statistics" in url or "statistics" in url):
            try:
                captured[url] = {"status": response.status, "body": response.text()}
                logger.info(f"CAPTURED {response.status}: {url[:120]}")
            except Exception as e:
                logger.warning(f"Skip {url}: {e}")

    profile_copy = tempfile.mkdtemp(prefix="chrome_profile_copy_")
    _copy_profile(CHROME_PROFILE, profile_copy)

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

        # Navigate to team page with explicit statistics tab hash
        url = f"https://www.sofascore.com/id/football/team/{team_id}/#tab:statistics"
        logger.info(f"Navigating to {url}")
        page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        logger.info(f"URL: {page.url}")
        logger.info(f"Title: {page.title()}")

        # Click Statistics tab
        selectors = ["text=Statistics", "text=Stats", "text=Statistik", "[data-tabid='statistics']"]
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

        # Wait for stats API calls
        page.wait_for_timeout(10000)

        # Screenshot
        try:
            page.screenshot(path=f"/tmp/team_stats_{team_id}.png")
        except Exception:
            pass

        context.close()

    with open(f"/tmp/captured_team_stats_{team_id}.json", "w") as f:
        json.dump(captured, f, indent=2)

    logger.info(f"Captured {len(captured)} calls")


if __name__ == "__main__":
    import time
    start = time.time()
    main(3140)
    logger.info(f"Elapsed: {time.time() - start:.1f}s")
