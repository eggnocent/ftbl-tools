"""
Browser-based exploration of Sofascore team stats.
Navigate to league stats page and intercept API responses.
"""
import json
import logging
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)


def main():
    from scrapling.fetchers import StealthySession

    with StealthySession(
        headless=True,
        solve_cloudflare=True,
        block_webrtc=True,
        timeout=60000,
        max_pages=2,
    ) as session:
        # First fetch the captcha page to solve the challenge
        logger.info("Solving captcha on captcha.html...")
        session.fetch(
            "https://www.sofascore.com/captcha.html?redirectUrl=https%3A%2F%2Fwww.sofascore.com%2F",
            wait_until="networkidle",
            timeout=90_000,
        )
        logger.info("Captcha page fetched.")

        page = session.context.new_page()

        captured: dict[str, int] = {}

        def on_response(response):
            url = response.url
            if "/api/v1/" in url:
                captured[url] = response.status
                logger.info(f"CAPTURED {response.status}: {url[:120]}")

        page.on("response", on_response)

        # Navigate to J1 league statistics page
        url = "https://www.sofascore.com/tournament/football/japan/j1-league/196"
        logger.info(f"Navigating to {url}")
        page.goto(url, wait_until="networkidle", timeout=120_000)
        logger.info(f"Page title: {page.title()}")
        logger.info(f"Page URL: {page.url}")
        # Dump a bit of body text
        body_text = page.eval_on_selector("body", "el => el.innerText.slice(0, 500)")
        logger.info(f"Body text: {body_text}")

        # Try clicking "Statistics" or "Stats" tab if exists
        for text in ["Statistics", "Stats", "Team stats", "Teams", "Table", "Standings"]:
            try:
                el = page.query_selector(f"text={text}")
                if el:
                    logger.info(f"Clicking tab: {text}")
                    el.click()
                    page.wait_for_timeout(5000)
                    break
            except Exception:
                pass

        # Save captured URLs to a file
        with open("/tmp/captured_team_stats.json", "w") as f:
            json.dump(captured, f, indent=2)

        logger.info(f"Captured {len(captured)} API responses")


if __name__ == "__main__":
    main()
