"""
Open Sofascore main page first, wait for challenge to solve, then open team stats page.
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
    import shutil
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

        # Step 1: Open Sofascore homepage and wait for challenge to solve
        logger.info("Step 1: Opening Sofascore homepage")
        page.goto("https://www.sofascore.com/id", wait_until="domcontentloaded", timeout=120_000)
        logger.info(f"Homepage URL: {page.url}")
        logger.info(f"Homepage title: {page.title()}")
        logger.info("Waiting 30s for challenge to solve...")
        page.wait_for_timeout(30000)

        # Step 2: Navigate to team stats page
        team_url = "https://www.sofascore.com/id/football/team/kashiwa-reysol/3140#tab:statistics"
        logger.info(f"Step 2: Navigating to {team_url}")
        page.goto(team_url, wait_until="networkidle", timeout=180_000)
        logger.info(f"Team page URL: {page.url}")
        logger.info(f"Team page title: {page.title()}")
        body = page.eval_on_selector("body", "el => el.innerText.slice(0, 500)")
        logger.info(f"Team page body: {body}")

        # Step 3: Click Statistics tab
        for text in ["Statistik", "Statistics", "Stats"]:
            try:
                el = page.query_selector(f"text={text}")
                if el:
                    logger.info(f"Clicking {text}")
                    el.click()
                    page.wait_for_timeout(5000)
                    break
            except Exception:
                pass

        page.wait_for_timeout(10000)

        try:
            page.screenshot(path="/tmp/team_stats_with_wait.png")
        except Exception:
            pass

        context.close()

    with open("/tmp/captured_team_stats_with_wait.json", "w") as f:
        json.dump(captured, f, indent=2)

    logger.info(f"Captured {len(captured)} API calls")


if __name__ == "__main__":
    main()
