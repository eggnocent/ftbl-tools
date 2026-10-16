"""
Open a Sofascore match page with Chrome profile and intercept /event/{id}/statistics.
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
EVENT_ID = 16348603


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

    stats_response: dict | None = None

    def on_response(response):
        nonlocal stats_response
        url = response.url
        if f"/event/{EVENT_ID}/statistics" in url:
            try:
                status = response.status
                body = response.text()
                stats_response = {"status": status, "body": body, "url": url}
                logger.info(f"CAPTURED {status}: {url}")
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

        # Try a few possible match page URLs
        urls = [
            f"https://www.sofascore.com/event/{EVENT_ID}",
            f"https://www.sofascore.com/match/kashiwa-reysol-vissel-kobe/{EVENT_ID}",
            f"https://www.sofascore.com/football/match/kashiwa-reysol-vissel-kobe/{EVENT_ID}",
        ]
        for url in urls:
            logger.info(f"Navigating to {url}")
            try:
                page.goto(url, wait_until="networkidle", timeout=180_000)
            except Exception as e:
                logger.warning(f"goto {url} timeout/error: {e}")
            logger.info(f"URL: {page.url}")
            logger.info(f"Title: {page.title()}")
            # Wait and screenshot
            page.wait_for_timeout(10000)
            try:
                page.screenshot(path=f"/tmp/match_{EVENT_ID}_{url.split('/')[-1]}.png")
            except Exception:
                pass
            if stats_response:
                break

        with open("/tmp/captured_match_stats.json", "w") as f:
            json.dump(stats_response or {}, f, indent=2)

        logger.info(f"stats_response captured: {stats_response is not None}")
        context.close()


if __name__ == "__main__":
    main()
