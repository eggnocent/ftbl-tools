"""
Diagnostic: baca DOM options dari #statsAccumulationType dan coba setiap option
untuk konfirmasi AJAX fires atau tidak.

Run: venv/bin/python -u test_ws_acctype_diag.py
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
    from backend.scraper.whoscored_http import (
        _async_init, _async_close, _async_dismiss_overlays,
        _async_discover_detailed_categories,
    )
    import backend.scraper.whoscored_http as ws_http

    await _async_init()
    page = ws_http._page

    logger.info(f"Navigating to {STATS_URL} ...")
    await page.goto(STATS_URL, wait_until="domcontentloaded", timeout=45_000)
    await asyncio.sleep(2)
    await _async_dismiss_overlays(page)
    logger.info("Waiting 7s for OddsChecker fingerprint...")
    await asyncio.sleep(7)

    # AJAX interceptor
    ajax_log: list[str] = []

    async def on_resp(response):
        if "getteamstatistics" in response.url:
            ajax_log.append(response.url)
            logger.info(f"INTERCEPT: {response.url[60:]}")

    page.on("response", on_resp)

    # Click Detailed tab
    logger.info("Clicking Detailed tab...")
    loc = page.locator('li:has-text("Detailed")').first
    await loc.click(timeout=6_000)

    # Wait for #category to appear
    for i in range(15):
        await asyncio.sleep(1)
        cats = await _async_discover_detailed_categories(page)
        if cats:
            break
    logger.info(f"Found {len(cats)} categories. Waiting 2s for auto-fire...")
    await asyncio.sleep(2)
    logger.info(f"AJAXes so far: {len(ajax_log)}")

    # ── Step 1: Read #statsAccumulationType options ──────────────────────────
    opts = await page.evaluate("""() => {
        const s = document.querySelector('#statsAccumulationType');
        if (!s) return {error: 'select not found'};
        return {
            disabled: s.disabled,
            value: s.value,
            innerHTML: s.innerHTML.slice(0, 500),
            options: Array.from(s.options).map(o => ({
                value: o.value, text: o.text.trim(), selected: o.selected
            }))
        };
    }""")
    logger.info(f"#statsAccumulationType state:\n{json.dumps(opts, indent=2)}")

    # ── Step 2: Change category once, see what auto-fire looks like ──────────
    prev_count = len(ajax_log)
    await page.select_option("#category", value="tackles")
    await asyncio.sleep(2)
    new_ajax = ajax_log[prev_count:]
    logger.info(f"After cat=tackles: {len(new_ajax)} new AJAX(es): {[u[60:] for u in new_ajax]}")

    # Read acc select again
    opts2 = await page.evaluate("""() => {
        const s = document.querySelector('#statsAccumulationType');
        if (!s) return {error: 'select not found'};
        return {value: s.value, options: Array.from(s.options).map(o => ({value: o.value, text: o.text.trim()}))}
    }""")
    logger.info(f"#statsAccumulationType after tackles: {json.dumps(opts2)}")

    # ── Step 3: Try EACH option in #statsAccumulationType ────────────────────
    if opts2.get("options"):
        for opt in opts2["options"]:
            ov = opt["value"]
            ot = opt["text"]
            prev_count = len(ajax_log)
            logger.info(f"\nTrying select_option value={ov!r} ({ot})...")

            # Force cycle first: select a DIFFERENT value
            other = [o["value"] for o in opts2["options"] if o["value"] != ov]
            if other:
                await page.select_option("#statsAccumulationType", value=other[0])
                await asyncio.sleep(1.5)
                fired = ajax_log[prev_count:]
                logger.info(f"  Cycle to {other[0]!r}: {len(fired)} AJAX(es)")
                prev_count = len(ajax_log)

            # Now select desired
            await page.select_option("#statsAccumulationType", value=ov)
            await asyncio.sleep(1.5)
            fired = ajax_log[prev_count:]
            if fired:
                logger.info(f"  select({ov!r}) → FIRED: {[u[60:120] for u in fired]}")
            else:
                logger.warning(f"  select({ov!r}) → NO AJAX within 1.5s")
    else:
        logger.error("No options found in #statsAccumulationType!")

    # ── Step 4: Try triggerHandler via Angular jqLite ────────────────────────
    logger.info("\n── Angular triggerHandler approach ──")
    prev_count = len(ajax_log)
    result = await page.evaluate("""() => {
        const sel = document.querySelector('#statsAccumulationType');
        if (!sel) return {error: 'not found'};
        const opts = Array.from(sel.options);
        if (opts.length < 2) return {error: 'no options'};
        // Pick an option different from current
        const target = opts.find(o => o.value !== sel.value) || opts[0];
        sel.value = target.value;
        try {
            angular.element(sel).triggerHandler('change');
            return {ok: true, value: target.value, text: target.text};
        } catch(e) {
            return {error: String(e)};
        }
    }""")
    logger.info(f"triggerHandler result: {result}")
    await asyncio.sleep(1.5)
    fired = ajax_log[prev_count:]
    if fired:
        logger.info(f"triggerHandler → FIRED: {[u[60:120] for u in fired]}")
    else:
        logger.warning(f"triggerHandler → NO AJAX")

    # ── Step 5: Check if page has Angular $scope on the controller ───────────
    scope_state = await page.evaluate("""() => {
        try {
            var sel = document.querySelector('#statsAccumulationType');
            if (!sel) return {error: 'not found'};
            var scope = angular.element(sel).scope();
            if (!scope) return {error: 'no scope'};
            // List scope properties that look relevant
            var keys = Object.keys(scope).filter(k => !k.startsWith('$$') && !k.startsWith('$') && typeof scope[k] !== 'function');
            var relevant = {};
            for (var k of keys) {
                if (k.toLowerCase().includes('stat') || k.toLowerCase().includes('acc') ||
                    k.toLowerCase().includes('loading') || k.toLowerCase().includes('field') ||
                    k.toLowerCase().includes('category') || k.toLowerCase().includes('subcategory')) {
                    relevant[k] = scope[k];
                }
            }
            return {keys_total: keys.length, relevant: relevant};
        } catch(e) {
            return {error: String(e)};
        }
    }""")
    logger.info(f"Angular scope (relevant): {json.dumps(scope_state, default=str, indent=2)}")

    page.remove_listener("response", on_resp)
    await _async_close()


if __name__ == "__main__":
    asyncio.run(_test())
