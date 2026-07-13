"""
Test: intercept Angular AJAX saat dropdown category diganti.
Tujuan: temukan exact URL yang Angular pakai untuk setiap category.
Khususnya subcategory param untuk category tanpa subfilter (tackles, interception, etc.)

Run: venv/bin/python -u test_ws_dropdown_intercept.py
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

# Categories to test: one with subfilter (shots), several without
TEST_CATEGORIES = ["tackles", "interception", "fouls", "passes", "goals"]


async def _test():
    from backend.scraper.whoscored_http import _async_init, _async_close
    import backend.scraper.whoscored_http as ws_http

    logger.info("Init browser...")
    await _async_init()
    page = ws_http._page

    # Track captured responses
    captured_urls: list[str] = []

    def on_response(response):
        url = response.url
        if "statisticsfeed" in url and "getteamstatistics" in url:
            captured_urls.append(url)
            logger.info(f"INTERCEPT [{response.status}]: {url}")

    page.on("response", on_response)

    # 1. Navigate to TeamStatistics, wait for OddsChecker fingerprint
    logger.info(f"Navigating to {STATS_URL} ...")
    await page.goto(STATS_URL, wait_until="domcontentloaded", timeout=45_000)
    logger.info("Waiting 8s for OddsChecker fingerprint...")
    await asyncio.sleep(8)

    # 2. Click Detailed tab
    logger.info("Clicking Detailed tab...")
    try:
        detailed = await page.wait_for_selector("li:has-text('Detailed')", timeout=10_000)
        pre_count = len(captured_urls)
        await detailed.click()
        # Wait for auto-fire (shots/zones)
        for _ in range(30):
            await asyncio.sleep(0.2)
            if len(captured_urls) > pre_count:
                break
        logger.info(f"Auto-fire captured: {captured_urls[pre_count:]}")
        await asyncio.sleep(1)
    except Exception as e:
        logger.error(f"Could not click Detailed tab: {e}")
        await _async_close()
        return

    # 3. For each test category, change dropdown and intercept
    for category in TEST_CATEGORIES:
        pre_count = len(captured_urls)
        logger.info(f"\n--- Testing category: {category} ---")

        # Try Playwright select_option (fires real browser events)
        try:
            await page.select_option("#category", value=category)
            logger.info(f"  select_option('{category}') called")
        except Exception as e:
            logger.warning(f"  select_option failed: {e}")
            continue

        # Wait for Angular to fire AJAX
        t0 = time.monotonic()
        for _ in range(30):  # up to 3s
            await asyncio.sleep(0.1)
            if len(captured_urls) > pre_count:
                break
        elapsed = time.monotonic() - t0
        new_urls = captured_urls[pre_count:]
        if new_urls:
            logger.info(f"  AJAX fired in {elapsed:.1f}s: {new_urls}")
            # Try to read the response body for the first one
        else:
            logger.warning(f"  No AJAX fired in {elapsed:.1f}s — trying triggerHandler...")
            # Try Angular jqLite triggerHandler
            try:
                triggered = await page.evaluate("""
                (category) => {
                    try {
                        var el = document.querySelector('#category');
                        if (!el) return 'NO_ELEMENT';
                        el.value = category;
                        angular.element(el).triggerHandler('change');
                        return 'OK_TRIGGER';
                    } catch(e) {
                        return 'ERROR: ' + String(e);
                    }
                }
                """, category)
                logger.info(f"  triggerHandler result: {triggered}")
                for _ in range(30):
                    await asyncio.sleep(0.1)
                    if len(captured_urls) > pre_count:
                        break
                new_urls2 = captured_urls[pre_count:]
                if new_urls2:
                    logger.info(f"  AJAX fired via triggerHandler: {new_urls2}")
                else:
                    logger.warning(f"  triggerHandler: still no AJAX")
            except Exception as e:
                logger.warning(f"  triggerHandler exception: {e}")

        await asyncio.sleep(0.5)

    # Print summary
    logger.info("\n=== INTERCEPT SUMMARY ===")
    for url in captured_urls:
        # Parse URL params
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        cat = params.get("category", ["?"])[0]
        subcat = params.get("subcategory", ["?"])[0]
        acctype = params.get("statsAccumulationType", ["?"])[0]
        field = params.get("field", [""])[0]
        logger.info(f"  cat={cat} subcat={subcat} acctype={acctype} field={field!r}")

    await _async_close()


if __name__ == "__main__":
    asyncio.run(_test())
