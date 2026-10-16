"""
Try various Sofascore team URL variants and report which one loads.
"""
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

    variants = [
        "https://www.sofascore.com/id/football/team/kashiwa-reysol/3140#tab:statistics",
        "https://www.sofascore.com/id/team/kashiwa-reysol/3140#tab:statistics",
        "https://www.sofascore.com/id/tim/kashiwa-reysol/3140#tab:statistics",
        "https://www.sofascore.com/team/football/kashiwa-reysol/3140#tab:statistics",
        "https://www.sofascore.com/team/kashiwa-reysol/3140#tab:statistics",
        "https://www.sofascore.com/football/team/kashiwa-reysol/3140#tab:statistics",
    ]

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

        for url in variants:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                logger.info(f"URL: {url}")
                logger.info(f"  Final: {page.url}")
                logger.info(f"  Title: {page.title()}")
                body = page.eval_on_selector("body", "el => el.innerText.slice(0, 100)")
                logger.info(f"  Body: {body}")
            except Exception as e:
                logger.warning(f"  Error for {url}: {e}")

        context.close()


if __name__ == "__main__":
    main()
