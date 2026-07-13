"""
Quick test: verifikasi Angular $http approach untuk statisticsfeed endpoint.
Harusnya return JSON, bukan HTML challenge page.

Run: venv/bin/python -u test_ws_angular_fetch.py
"""
import asyncio
import logging
import sys
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
logger = logging.getLogger(__name__)

_ROOT = Path(__file__).parent
sys.path.insert(0, str(_ROOT))


async def _test():
    from backend.scraper.whoscored_http import (
        _async_init,
        _async_close,
        _async_fetch_js,
    )

    logger.info("Init browser...")
    await _async_init()
    import backend.scraper.whoscored_http as ws_http
    page = ws_http._page

    # 1. Navigate ke TeamStatistics page (warm-up + context needed)
    stats_url = (
        "https://www.whoscored.com/Regions/252/Tournaments/2"
        "/Seasons/10743/Stages/24533/TeamStatistics"
    )
    logger.info(f"Navigating to {stats_url}...")
    await page.goto(stats_url, wait_until="domcontentloaded", timeout=45_000)
    import asyncio as _asyncio
    await _asyncio.sleep(4)

    # 2. Click Detailed tab to activate Angular context
    try:
        detailed = await page.wait_for_selector("li:has-text('Detailed')", timeout=10_000)
        await detailed.click()
        await _asyncio.sleep(3)
        logger.info("Clicked Detailed tab")
    except Exception as e:
        logger.warning(f"Could not click Detailed tab: {e}")

    await _asyncio.sleep(2)

    # 3. Test the fetch — one combination: Overall/tackles/all/per_game
    test_url = (
        "https://www.whoscored.com/statisticsfeed/1/getteamstatistics"
        "?category=tackles&subcategory=all&statsAccumulationType=0"
        "&field=&stageId=24533&sortBy=Rating&page=1&isCurrent=true"
        "&timeOfTheGameStart=0&timeOfTheGameEnd=5&formation=&against="
    )
    logger.info(f"Testing fetch: {test_url}")
    status, body = await _async_fetch_js(test_url)

    logger.info(f"Status: {status}")
    logger.info(f"Body[:200]: {body[:200]!r}")

    if body.strip().startswith("{") or body.strip().startswith("["):
        logger.info("SUCCESS — got JSON response!")
        import json
        try:
            data = json.loads(body)
            teams = data.get("teamStatisticItems", [])
            logger.info(f"Teams in response: {len(teams)}")
            if teams:
                logger.info(f"First team: {teams[0].get('teamName', '?')} — {list(teams[0].keys())[:8]}")
        except Exception as e:
            logger.warning(f"JSON parse error: {e}")
    elif "DOCTYPE" in body[:50] or "<html" in body[:50].lower():
        logger.error("FAILED — got HTML (Cloudflare/challenge page)")
        logger.error(f"Body[:300]: {body[:300]!r}")
    else:
        logger.warning(f"Unknown response: {body[:300]!r}")

    await _async_close()


if __name__ == "__main__":
    asyncio.run(_test())
