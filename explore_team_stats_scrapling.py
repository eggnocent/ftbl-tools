"""
Try to fetch Sofascore team statistics page using Scrapling session.
"""
import json
import logging
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)


def main():
    from scrapling.fetchers import StealthySession

    url = "https://www.sofascore.com/id/football/team/kashiwa-reysol/3140#tab:statistics"
    logger.info(f"Fetching {url}")

    with StealthySession(
        headless=True,
        solve_cloudflare=True,
        block_webrtc=True,
        timeout=120_000,
    ) as session:
        response = session.fetch(url, wait_until="networkidle", timeout=120_000)
        logger.info(f"Status: {response.status}")
        logger.info(f"URL: {response.url}")
        logger.info(f"Body length: {len(response.text)}")
        logger.info(f"Body preview: {response.text[:500]}")

        # Save body
        with open("/tmp/team_stats_scrapling.html", "w") as f:
            f.write(response.text)

        # Try to capture API calls by evaluating in browser
        try:
            api_calls = session.page.evaluate("() => { return []; }")  # placeholder
            logger.info(f"API calls: {api_calls}")
        except Exception as e:
            logger.warning(f"Could not evaluate: {e}")


if __name__ == "__main__":
    main()
