"""
Navigate directly to team statistics page on Sofascore and capture API calls.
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

        # Try several team stats URLs
        urls = [
            "https://www.sofascore.com/team/football/kashiwa-reysol/3140/statistics",
            "https://www.sofascore.com/team/football/kashiwa-reysol/3140/season/96370/statistics",
            "https://www.sofascore.com/team/football/kashiwa-reysol/3140",
        ]
        for url in urls:
            logger.info(f"Navigating to {url}")
            try:
                page.goto(url, wait_until="networkidle", timeout=120_000)
            except Exception as e:
                logger.warning(f"goto {url} timeout: {e}")
            logger.info(f"URL: {page.url}")
            logger.info(f"Title: {page.title()}")
            try:
                page.screenshot(path=f"/tmp/sofascore_{url.split('/')[-1]}.png")
            except Exception:
                pass
            # Save page source
            try:
                with open(f"/tmp/sofascore_{url.split('/')[-1]}.html", "w") as f:
                    f.write(page.content())
            except Exception:
                pass

        # Try clicking any visible stats/season tab
        for selector in ["text=Statistics", "text=Stats", "text=Season", "[data-tabid]", "button"]:
            try:
                els = page.query_selector_all(selector)
                for el in els[:5]:
                    text = el.inner_text().strip() if el else ""
                    logger.info(f"Found element '{selector}': {text[:40]}")
            except Exception:
                pass

        page.wait_for_timeout(10000)
        context.close()

    with open("/tmp/captured_team_stats_direct.json", "w") as f:
        json.dump(captured, f, indent=2)

    logger.info(f"Captured {len(captured)} calls")
    for u in list(captured.keys())[:20]:
        logger.info(f"  - {u}")


if __name__ == "__main__":
    main()
