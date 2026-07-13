"""
Test: intercept Angular's auto-fire AJAX on Detailed tab click.
Jika ini berhasil (return JSON), artinya fingerprint sudah di-setup saat page load
dan kita perlu tunggu fingerprint sebelum panggil API manual.

Run: venv/bin/python -u test_ws_intercept_autofire.py
"""
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
logger = logging.getLogger(__name__)

_ROOT = Path(__file__).parent
sys.path.insert(0, str(_ROOT))

STATS_URL = (
    "https://www.whoscored.com/Regions/252/Tournaments/2"
    "/Seasons/10743/Stages/24533/TeamStatistics"
)


async def _test():
    from backend.scraper.whoscored_http import _async_init, _async_close
    import backend.scraper.whoscored_http as ws_http

    logger.info("Init browser...")
    await _async_init()
    page = ws_http._page

    # Track captured responses
    captured = []

    def on_response(response):
        url = response.url
        if "statisticsfeed" in url or "getteamstatistics" in url:
            logger.info(f"INTERCEPT: {url[:120]} status={response.status}")
            captured.append(response)

    page.on("response", on_response)

    # 1. Navigate to TeamStatistics
    logger.info(f"Navigating to {STATS_URL} ...")
    await page.goto(STATS_URL, wait_until="domcontentloaded", timeout=45_000)
    logger.info("Page loaded. Waiting 8s for OddsChecker fingerprint to complete...")
    await asyncio.sleep(8)

    logger.info(f"Cookies after page load: {len(await page.context.cookies())} cookies")

    # Print any oddschecker/statsaccumulation-related cookies
    cookies = await page.context.cookies()
    oc_cookies = [c for c in cookies if "odd" in c.get("name","").lower() or "fp" in c.get("name","").lower() or "verify" in c.get("name","").lower()]
    if oc_cookies:
        logger.info(f"OddsChecker-related cookies: {oc_cookies}")
    else:
        logger.info("No OddsChecker-related cookies found")

    # Check all cookie names
    logger.info(f"All cookie names: {[c['name'] for c in cookies]}")

    # 2. Click Detailed tab and intercept auto-fire AJAX
    pre_count = len(captured)
    logger.info("Clicking Detailed tab...")
    t0 = time.monotonic()
    try:
        detailed = await page.wait_for_selector("li:has-text('Detailed')", timeout=10_000)
        await detailed.click()
    except Exception as e:
        logger.error(f"Could not click Detailed tab: {e}")
        await _async_close()
        return

    # Wait for auto-fire AJAX
    logger.info("Waiting up to 5s for auto-fire AJAX...")
    for _ in range(50):
        await asyncio.sleep(0.1)
        if len(captured) > pre_count:
            break

    elapsed = time.monotonic() - t0
    new_responses = captured[pre_count:]
    logger.info(f"Captured {len(new_responses)} new statisticsfeed responses in {elapsed:.1f}s")

    for r in new_responses:
        try:
            body = await r.body()
            text = body.decode("utf-8", errors="replace")
            logger.info(f"Response URL: {r.url[:120]}")
            logger.info(f"Response status: {r.status}")
            logger.info(f"Body[:200]: {text[:200]!r}")
            if text.strip().startswith("{") or text.strip().startswith("["):
                logger.info("SUCCESS — Angular auto-fire returns JSON!")
                try:
                    data = json.loads(text)
                    teams = data.get("teamStatisticItems", [])
                    logger.info(f"Teams: {len(teams)}")
                    if teams:
                        logger.info(f"First team: {teams[0].get('teamName','?')}")
                except Exception as e2:
                    logger.warning(f"JSON parse error: {e2}")
            elif "DOCTYPE" in text[:50] or "<html" in text[:50].lower():
                logger.error("FAILED — auto-fire ALSO returns HTML (OddsChecker block)")
                logger.error(f"Body[:300]: {text[:300]!r}")
            else:
                logger.warning(f"Unknown auto-fire response: {text[:200]!r}")
        except Exception as e:
            logger.warning(f"Could not read response body: {e}")

    if not new_responses:
        logger.warning("No statisticsfeed AJAX intercepted after clicking Detailed tab")
        # Try waiting longer
        logger.info("Waiting additional 5s...")
        await asyncio.sleep(5)
        new2 = captured[pre_count:]
        logger.info(f"After extra wait: {len(new2)} total statisticsfeed responses")

    # 3. Now try manual Angular $http call and compare
    logger.info("\n--- Testing manual Angular $http call ---")
    from backend.scraper.whoscored_http import _async_fetch_js
    test_url = (
        "https://www.whoscored.com/statisticsfeed/1/getteamstatistics"
        "?category=tackles&subcategory=all&statsAccumulationType=0"
        "&field=&stageId=24533&sortBy=Rating&page=1&isCurrent=true"
        "&timeOfTheGameStart=0&timeOfTheGameEnd=5&formation=&against="
    )
    status, body = await _async_fetch_js(test_url)
    logger.info(f"Manual $http status: {status}")
    logger.info(f"Manual $http body[:200]: {body[:200]!r}")
    if body.strip().startswith("{"):
        logger.info("SUCCESS — manual $http now returns JSON after page loaded!")
    elif "DOCTYPE" in body[:50]:
        logger.error("FAILED — manual $http still returns HTML")

    await _async_close()


if __name__ == "__main__":
    asyncio.run(_test())
