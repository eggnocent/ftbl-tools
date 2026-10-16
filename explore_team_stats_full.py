"""
Open exact Sofascore team stats URL and wait for challenge/page load.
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

    captured: dict[str, int] = {}

    def on_response(response):
        url = response.url
        if "/api/v1/" in url:
            captured[url] = response.status
            logger.info(f"CAPTURED {response.status}: {url[:120]}")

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

        # Exact URL as requested
        url = "https://www.sofascore.com/id/football/team/kashiwa-reysol/3140#tab:statistics"
        logger.info(f"Navigating to {url}")

        # First go to captcha page to solve challenge
        page.goto("https://www.sofascore.com/captcha.html", wait_until="domcontentloaded", timeout=120_000)
        logger.info(f"Captcha URL: {page.url}")
        logger.info(f"Captcha title: {page.title()}")
        body = page.eval_on_selector("body", "el => el.innerText.slice(0, 200)")
        logger.info(f"Captcha body: {body}")

        # Wait for challenge solve
        page.wait_for_timeout(15000)

        # Now navigate to team stats page
        logger.info("Navigating to team stats page...")
        page.goto(url, wait_until="networkidle", timeout=180_000)
        logger.info(f"Final URL: {page.url}")
        logger.info(f"Final title: {page.title()}")
        body = page.eval_on_selector("body", "el => el.innerText.slice(0, 500)")
        logger.info(f"Final body: {body}")

        # Screenshot
        try:
            page.screenshot(path="/tmp/team_stats_full.png")
        except Exception:
            pass

        # Try clicking Statistics tab just in case
        for text in ["Statistics", "Stats", "Statistik"]:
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
        context.close()

    with open("/tmp/captured_team_stats_full.json", "w") as f:
        json.dump(captured, f, indent=2)

    logger.info(f"Captured {len(captured)} API calls")


if __name__ == "__main__":
    main()
