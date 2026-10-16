"""
Use original Chrome profile directly (no copy) to access team stats page.
"""
import json
import logging
import os
import shutil
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)

CHROME_PATH = shutil.which("google-chrome") or "/usr/bin/google-chrome"
CHROME_PROFILE = os.path.expanduser("~/.config/google-chrome")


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

    with sync_playwright() as p:
        logger.info("Launching Chrome with ORIGINAL profile (must be closed)...")
        context = p.chromium.launch_persistent_context(
            CHROME_PROFILE,
            headless=False,
            executable_path=CHROME_PATH,
            args=[
                "--remote-debugging-port=9222",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-gpu",
            ],
            viewport={"width": 1366, "height": 768},
            timeout=60000,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.on("response", on_response)

        team_url = "https://www.sofascore.com/id/football/team/kashiwa-reysol/3140#tab:statistics"
        logger.info(f"Navigating to {team_url}")
        page.goto(team_url, wait_until="networkidle", timeout=180_000)
        logger.info(f"URL: {page.url}")
        logger.info(f"Title: {page.title()}")
        body = page.eval_on_selector("body", "el => el.innerText.slice(0, 500)")
        logger.info(f"Body: {body}")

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

        try:
            page.screenshot(path="/tmp/team_stats_original_profile.png")
        except Exception:
            pass

        page.wait_for_timeout(10000)
        context.close()

    with open("/tmp/captured_team_stats_original_profile.json", "w") as f:
        json.dump(captured, f, indent=2)

    logger.info(f"Captured {len(captured)} API calls")


if __name__ == "__main__":
    main()
