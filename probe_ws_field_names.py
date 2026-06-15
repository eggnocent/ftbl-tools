"""
Minimal probe: capture actual WhoScored server field names for key categories.
Navigates to EPL Detailed stats, intercepts AJAX for tackles + shots + passes
+ interception + fouls + cards + clearances + dribbles + aerial + goals +
key-passes + assists, and writes actual field names to probe_ws_fields.json.

Run: venv/bin/python -u probe_ws_field_names.py

Output: probe_ws_fields.json with per-category actual field names.
"""
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
logger = logging.getLogger(__name__)

sys.path.insert(0, str(Path(__file__).parent))

STATS_URL = (
    "https://www.whoscored.com/Regions/252/Tournaments/2"
    "/Seasons/10743/Stages/24533/TeamStatistics"
)

_METADATA_KEYS = frozenset({
    "name", "teamId", "teamName", "teamRegionName", "seasonId", "seasonName",
    "tournamentId", "isOpta", "tournamentRegionId", "tournamentRegionCode",
    "tournamentRegionName", "regionCode", "tournamentName",
    "rating", "ranking", "apps", "minsPlayed",
})

# Categories we want to probe — fires first enabled subcat per category
PROBE_CATS = [
    "tackles", "interception", "fouls", "cards", "offsides",
    "clearances", "blocks", "saves",
    "shots", "goals", "dribbles", "possession-loss", "aerial",
    "passes", "key-passes", "assists",
]


async def _probe():
    from backend.scraper.whoscored_http import (
        _async_init, _async_close, _async_dismiss_overlays,
        _async_discover_detailed_categories, _async_discover_subcategories,
    )
    import backend.scraper.whoscored_http as ws_http

    logger.info("Init browser...")
    await _async_init()
    page = ws_http._page

    logger.info(f"Navigating to {STATS_URL}")
    await page.goto(STATS_URL, wait_until="domcontentloaded", timeout=45_000)
    await asyncio.sleep(2)
    await _async_dismiss_overlays(page)
    logger.info("Waiting 7s for fingerprint check...")
    await asyncio.sleep(7)

    # AJAX queue
    ajax_queue: asyncio.Queue = asyncio.Queue()

    async def on_resp(response):
        if "getteamstatistics" in response.url:
            try:
                body = await response.body()
                await ajax_queue.put((response.url, body))
            except Exception:
                pass

    page.on("response", on_resp)

    # Click Detailed tab
    logger.info("Clicking Detailed tab...")
    try:
        loc = page.locator('li:has-text("Detailed")').first
        await loc.click(timeout=6_000)
    except Exception as e:
        logger.error(f"Tab click failed: {e}")
        await _async_close()
        return {}

    # Wait for #category
    cats = []
    for _ in range(15):
        await asyncio.sleep(1)
        cats = await _async_discover_detailed_categories(page)
        if cats:
            break
    if not cats:
        logger.error("No categories discovered")
        await _async_close()
        return {}
    logger.info(f"Found {len(cats)} categories")

    # Drain initial auto-fire
    try:
        await asyncio.wait_for(ajax_queue.get(), timeout=4.0)
    except asyncio.TimeoutError:
        pass
    while not ajax_queue.empty():
        try:
            ajax_queue.get_nowait()
        except Exception:
            break

    async def wait_for_ajax(expected_cat: str, timeout: float = 8.0):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                url, body = await asyncio.wait_for(ajax_queue.get(), timeout=min(remaining, 1.5))
                if f"category={expected_cat}" in url and "statsAccumulationType=0" in url:
                    return url, body
                logger.debug(f"  discarded stale: {url[60:120]}")
            except asyncio.TimeoutError:
                pass

    results = {}

    for cat_val in PROBE_CATS:
        cat_info = next((c for c in cats if c["value"] == cat_val), None)
        if not cat_info:
            logger.warning(f"  {cat_val}: not found in page categories (skipping)")
            continue

        await page.select_option("#category", value=cat_val)
        result = await wait_for_ajax(cat_val, timeout=8.0)

        if not result:
            logger.warning(f"  {cat_val}: TIMEOUT waiting for AJAX")
            results[cat_val] = {"status": "TIMEOUT", "fields": [], "sample": {}, "request_url": ""}
            continue

        url, body = result
        try:
            data = json.loads(body.decode())
        except Exception as e:
            logger.warning(f"  {cat_val}: JSON parse error: {e}")
            results[cat_val] = {"status": "PARSE_ERROR", "fields": [], "sample": {}, "request_url": url}
            continue

        teams = data.get("teamTableStats", [])
        if not teams:
            logger.warning(f"  {cat_val}: empty teamTableStats")
            results[cat_val] = {"status": "EMPTY", "fields": [], "sample": {}, "request_url": url}
            continue

        sample = teams[0]
        stat_fields = [k for k in sample if k not in _METADATA_KEYS]
        sample_vals = {k: sample[k] for k in stat_fields}

        logger.info(f"  {cat_val}: {len(teams)} teams, {len(stat_fields)} stat fields: {stat_fields}")
        results[cat_val] = {
            "status": "OK",
            "n_teams": len(teams),
            "fields": stat_fields,
            "sample": sample_vals,
            "request_url": url,
            "all_field_occurrences": {
                f: sum(1 for t in teams if f in t and t[f] is not None)
                for f in stat_fields
            },
            # Full team-level data for shadow analysis
            "teams_full": [
                {k: v for k, v in t.items()}
                for t in teams
            ],
        }

    page.remove_listener("response", on_resp)
    await _async_close()
    return results


def main():
    results = asyncio.run(_probe())
    out_path = Path(__file__).parent / "probe_ws_fields.json"
    out_path.write_text(json.dumps(results, indent=2, ensure_ascii=False))
    logger.info(f"Results written to {out_path}")

    # Print summary table
    print("\n=== FIELD AUDIT SUMMARY ===")
    print(f"{'Category':<20} {'Status':<12} {'N_fields':<10} {'Fields'}")
    for cat, info in results.items():
        fields = info.get("fields", [])
        print(f"  {cat:<18} {info['status']:<12} {len(fields):<10} {fields}")

    # Specifically report tackles
    if "tackles" in results and results["tackles"]["status"] == "OK":
        print("\n=== TACKLES (actual server fields) ===")
        for f, v in results["tackles"]["sample"].items():
            print(f"  {f}: {v}")


if __name__ == "__main__":
    main()
