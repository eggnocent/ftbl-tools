"""
Test: single-AJAX-per-cat-subcat approach for WhoScored Detailed tab.
Category change fires AJAX with acc=0 (per_game); subcategory change fires
a second AJAX for additional subcats. Rate modes are derived, not re-scraped.

Expected: N_cats × N_enabled_subcats OK (server always returns per_game).

Run: venv/bin/python -u test_ws_full_interception.py
"""
import asyncio
import json
import logging
import sys
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

_ROOT = Path(__file__).parent
sys.path.insert(0, str(_ROOT))

STATS_URL = (
    "https://www.whoscored.com/Regions/252/Tournaments/2"
    "/Seasons/10743/Stages/24533/TeamStatistics"
)

# Test with 3 categories to keep runtime short (~2 min)
TEST_CATS = ["shots", "tackles", "passes"]


async def _test():
    from backend.scraper.whoscored_http import (
        _async_init,
        _async_close,
        _async_dismiss_overlays,
        _async_discover_detailed_categories,
        _async_discover_subcategories,
    )
    import backend.scraper.whoscored_http as ws_http

    logger.info("Init browser...")
    await _async_init()
    page = ws_http._page

    logger.info(f"Navigating to {STATS_URL} ...")
    await page.goto(STATS_URL, wait_until="domcontentloaded", timeout=45_000)
    await asyncio.sleep(2)
    await _async_dismiss_overlays(page)
    logger.info("Waiting 7s for OddsChecker fingerprint...")
    await asyncio.sleep(7)

    # Setup AJAX queue
    ajax_queue: asyncio.Queue = asyncio.Queue()

    async def on_resp(response):
        if "getteamstatistics" in response.url:
            try:
                body = await response.body()
                await ajax_queue.put((response.url, response.status, body))
            except Exception:
                pass

    page.on("response", on_resp)

    # Click Detailed tab
    logger.info("Clicking Detailed tab...")
    try:
        loc = page.locator('li:has-text("Detailed")').first
        await loc.click(timeout=6_000)
    except Exception as e:
        logger.error(f"Click failed: {e}")
        await _async_close()
        return

    # Wait for #category
    cats = []
    for _ in range(15):
        await asyncio.sleep(1)
        cats = await _async_discover_detailed_categories(page)
        if cats:
            break

    if not cats:
        logger.error("No categories found!")
        await _async_close()
        return

    logger.info(f"Found {len(cats)} categories")

    # Discover subcategories for test cats
    subcat_map = {}
    for cat in cats:
        if cat["value"] in TEST_CATS:
            subcats = await _async_discover_subcategories(page, cat["value"])
            subcat_map[cat["value"]] = subcats

    # Helpers (mirrors logic in _async_scrape_detailed_tab)
    async def timed_drain(label: str = "", wait_s: float = 3.0):
        try:
            url, _, _ = await asyncio.wait_for(ajax_queue.get(), timeout=wait_s)
            logger.debug(f"timed_drain consumed ({label}): {url[60:120]}")
        except asyncio.TimeoutError:
            logger.debug(f"timed_drain: no auto-fire within {wait_s}s ({label})")
        while not ajax_queue.empty():
            try:
                ajax_queue.get_nowait()
            except Exception:
                break

    async def wait_for_ajax(
        expected_cat: str,
        expected_sub: str | None = None,
        timeout: float = 6.0,
    ) -> tuple[str, bytes] | None:
        import time

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                url, status, body = await asyncio.wait_for(
                    ajax_queue.get(), timeout=min(remaining, 1.5)
                )
                ok = f"category={expected_cat}" in url and "statsAccumulationType=0" in url
                if ok and expected_sub is not None:
                    ok = f"subcategory={expected_sub}" in url
                if ok:
                    return url, body
                logger.debug(f"  discarded stale: {url[60:120]}")
            except asyncio.TimeoutError:
                pass

    # Drain tab auto-fire
    await timed_drain("tab click auto-fire", wait_s=4.0)

    ok_count = failed_count = 0
    _current_cat = None

    for cat_val in TEST_CATS:
        cat_info = next((c for c in cats if c["value"] == cat_val), None)
        if not cat_info:
            logger.warning(f"Category {cat_val} not found in discovered cats")
            continue

        subcats = subcat_map.get(cat_val, [{"value": "default", "enabled": False}])
        logger.info(f"\n=== Category: {cat_val}, {len(subcats)} subcat(s) ===")

        # First subcat via category auto-fire
        first_sub = subcats[0]
        first_val = first_sub["value"]
        is_first_enabled = first_sub.get("enabled", False)

        await page.select_option("#category", value=cat_val)
        _current_cat = cat_val

        exp_sub = first_val if is_first_enabled else None
        result = await wait_for_ajax(cat_val, expected_sub=exp_sub, timeout=6.0)

        if result:
            req_url, body = result
            data = json.loads(body.decode())
            teams = data.get("teamTableStats", [])
            logger.info(
                f"  FIRST SUB '{first_val}' (enabled={is_first_enabled}): "
                f"{len(teams)} teams — acc=0 (per_game, 4 modes derived)"
            )
            logger.debug(f"  URL: ...{req_url[60:]}")
            ok_count += 1
        else:
            logger.warning(f"  TIMEOUT waiting for {cat_val}/{first_val}")
            failed_count += 1

        # Additional subcats (explicit change)
        for subcat in subcats[1:]:
            if not subcat.get("enabled", False):
                continue
            sub_val = subcat["value"]
            try:
                await page.select_option("#subcategory", value=sub_val)
            except Exception as e:
                logger.warning(f"  select_option #subcategory={sub_val} failed: {e}")
                failed_count += 1
                continue

            result = await wait_for_ajax(cat_val, expected_sub=sub_val, timeout=6.0)
            if result:
                req_url, body = result
                data = json.loads(body.decode())
                teams = data.get("teamTableStats", [])
                logger.info(
                    f"  SUB '{sub_val}': {len(teams)} teams"
                )
                ok_count += 1
            else:
                logger.warning(f"  TIMEOUT {cat_val}/{sub_val}")
                failed_count += 1

    logger.info(f"\n=== RESULTS: {ok_count} OK, {failed_count} FAILED ===")
    logger.info(
        "(Each OK = 1 AJAX captured → 4 rate modes derived; "
        "NO acc_type cycling needed)"
    )

    page.remove_listener("response", on_resp)
    await _async_close()


if __name__ == "__main__":
    asyncio.run(_test())
