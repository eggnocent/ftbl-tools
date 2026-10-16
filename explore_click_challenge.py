"""
Try to click the Cloudflare challenge widget and then access team stats page.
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


def click_challenge(page, timeout: int = 30_000):
    """Attempt to click the Cloudflare challenge widget."""
    import time
    start = time.time()
    while time.time() - start < timeout / 1000:
        try:
            iframes = page.query_selector_all("iframe[src*='challenges.cloudflare']")
            if iframes:
                logger.info(f"Found {len(iframes)} Cloudflare iframes")
                for iframe in iframes:
                    try:
                        box = iframe.bounding_box()
                        if box:
                            logger.info(f"Clicking iframe at {box['x'] + box['width']/2}, {box['y'] + box['height']/2}")
                            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                            return True
                    except Exception:
                        pass

            selectors = [
                "input[type='checkbox']",
                "[data-sitekey]",
                ".cf-turnstile",
                "#cf-turnstile",
                "[id*='turnstile']",
                "[class*='turnstile']",
                "[id*='challenge']",
                "[class*='challenge']",
            ]
            for sel in selectors:
                el = page.query_selector(sel)
                if el:
                    logger.info(f"Found challenge element: {sel}")
                    el.click()
                    return True

            viewport = page.viewport_size
            if viewport:
                logger.info(f"Clicking center of page at {viewport['width']/2}, {viewport['height']/2}")
                page.mouse.click(viewport["width"] / 2, viewport["height"] / 2)
        except Exception as e:
            logger.warning(f"Click attempt failed: {e}")
        page.wait_for_timeout(2000)
    return False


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

        team_url = "https://www.sofascore.com/id/football/team/kashiwa-reysol/3140#tab:statistics"
        logger.info(f"Step 1: Opening {team_url}")
        page.goto(team_url, wait_until="domcontentloaded", timeout=120_000)
        logger.info(f"URL after open: {page.url}")
        logger.info(f"Title: {page.title()}")
        body = page.eval_on_selector("body", "el => el.innerText.slice(0, 200)")
        logger.info(f"Body: {body}")

        if "captcha" in page.url.lower() or "verifying" in (body or "").lower():
            logger.info("Step 2: Attempting to click challenge")
            click_challenge(page, timeout=60_000)
            logger.info("Step 3: Waiting 30s after click attempts...")
            page.wait_for_timeout(30000)
        else:
            logger.info("No captcha detected, waiting for page load...")
            page.wait_for_timeout(10000)

        logger.info(f"URL after wait: {page.url}")
        logger.info(f"Title after wait: {page.title()}")
        body = page.eval_on_selector("body", "el => el.innerText.slice(0, 500)")
        logger.info(f"Body after wait: {body}")

        if "captcha" not in page.url.lower():
            logger.info("Step 4: Clicking Statistics tab")
            # Try multiple selectors for the Statistics tab
            selectors = [
                "button:has-text('Statistik')",
                "a:has-text('Statistik')",
                "[role='tab']:has-text('Statistik')",
                "text=Statistik",
                "xpath=//button[.//text()='Statistik']",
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

            # Try using JavaScript to find and click the Statistik tab
            try:
                page.evaluate("""() => {
                    const tabs = Array.from(document.querySelectorAll('*'));
                    const statTab = tabs.find(el => el.textContent.trim() === 'Statistik' && (el.tagName === 'BUTTON' || el.tagName === 'A' || el.getAttribute('role') === 'tab'));
                    if (statTab) {
                        statTab.click();
                        return 'clicked ' + statTab.tagName;
                    }
                    return 'not found';
                }""")
            except Exception as e:
                logger.warning(f"JS click failed: {e}")

            page.wait_for_timeout(10000)

        try:
            page.screenshot(path="/tmp/team_stats_click_challenge.png")
        except Exception:
            pass

        page.wait_for_timeout(10000)
        context.close()

    with open("/tmp/captured_click_challenge.json", "w") as f:
        json.dump(captured, f, indent=2)

    logger.info(f"Captured {len(captured)} API calls")


if __name__ == "__main__":
    main()
