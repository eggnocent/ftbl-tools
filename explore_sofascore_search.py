"""
Test Sofascore search to find league page URLs.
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


def _copy_profile(src: str, dst: str) -> None:
    ignore = shutil.ignore_patterns(
        "Cache", "Code Cache", "GPUCache", "Service Worker",
        "File System", "blob_storage", "databases", "IndexedDB",
        "Local Storage", "Session Storage", "WebStorage",
        "SingletonCookie", "SingletonLock", "SingletonSocket",
    )
    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)


def _on_captcha(page, timeout: int = 60_000) -> bool:
    import time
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
                            logger.info("  Clicked iframe")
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


def main():
    from patchright.sync_api import sync_playwright

    profile_copy = tempfile.mkdtemp(prefix="chrome_profile_copy_")
    _copy_profile(CHROME_PROFILE, profile_copy)

    query = "Serie B"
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

        # Navigate to search
        url = f"https://www.sofascore.com/id/football/search?q={query.replace(' ', '+')}"
        logger.info(f"Opening {url}")
        page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        if "captcha" in page.url.lower():
            logger.info("Captcha detected, clicking...")
            _on_captcha(page)

        logger.info(f"URL: {page.url}")
        logger.info(f"Title: {page.title()}")
        body = page.eval_on_selector("body", "el => el.innerText.slice(0, 500)")
        logger.info(f"Body: {body}")

        # Save screenshot
        page.screenshot(path="/tmp/sofascore_search.png")

        context.close()


if __name__ == "__main__":
    main()
