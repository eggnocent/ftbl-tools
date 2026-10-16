"""
Try using scrapling (StealthyFetcher) to bypass Cloudflare on team stats page.
"""
import json
import logging
import shutil
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)

CHROME_PATH = shutil.which("google-chrome") or "/usr/bin/google-chrome"


def main():
    from scrapling import StealthyFetcher

    fetcher = StealthyFetcher()
    StealthyFetcher.configure(browser="chrome")
    page = fetcher.fetch("https://www.sofascore.com/id/football/team/kashiwa-reysol/3140#tab:statistics")

    logger.info(f"URL: {page.url}")
    logger.info(f"Title: {page.title}")
    logger.info(f"Body: {page.text[:200]}")

    # Save screenshot
    try:
        page.screenshot("/tmp/scrapling_team_stats.png")
    except Exception:
        pass


if __name__ == "__main__":
    main()
