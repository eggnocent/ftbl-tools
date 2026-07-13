"""
Debug: cek endpoint apa yang di-fire saat klik H2H dan Odds tab.
Run: venv/bin/python -u test_sofascore_tabs.py
"""

import asyncio
import json
import logging
import sys
from urllib.parse import urlparse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    handlers=[logging.StreamHandler(sys.stdout)])

_BASE = "https://www.sofascore.com"
_UA   = "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"
_EVENT_ID = 15526122


async def _run():
    from playwright.async_api import async_playwright

    all_sofa_responses = []

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        ctx = await browser.new_context(user_agent=_UA, viewport={"width":1366,"height":768})
        page = await ctx.new_page()

        async def on_resp(r):
            if "sofascore" not in r.url:
                return
            if any(r.url.endswith(e) for e in (".js",".css",".png",".ico",".woff")):
                return
            try:
                body = await r.body()
                all_sofa_responses.append({
                    "url": r.url, "status": r.status,
                    "size": len(body), "body": body.decode("utf-8","replace"),
                    "phase": "?"
                })
            except Exception:
                pass

        page.on("response", on_resp)

        # Warm-up
        await page.goto(_BASE + "/", wait_until="domcontentloaded", timeout=60_000)
        logging.info(f"Homepage OK: {await page.title()}")
        import asyncio as _a; await _a.sleep(2)

        # Mark phase: navigate ke event
        for r in all_sofa_responses: r["phase"] = "homepage"
        phase_start = len(all_sofa_responses)

        await page.goto(f"{_BASE}/event/{_EVENT_ID}", wait_until="domcontentloaded", timeout=30_000)
        logging.info(f"Event page OK: {await page.title()}")
        await asyncio.sleep(8)

        for r in all_sofa_responses[phase_start:]: r["phase"] = "event_load"
        phase_start = len(all_sofa_responses)

        # Klik H2H tab
        logging.info("=== KLIK H2H TAB ===")
        for sel in ["button:has-text('H2H')", "a[href*='h2h']", "a:has-text('H2H')"]:
            try:
                el = await page.wait_for_selector(sel, timeout=4000)
                if el:
                    await el.click()
                    logging.info(f"  Klik: {sel}")
                    break
            except Exception:
                pass
        await asyncio.sleep(8)
        for r in all_sofa_responses[phase_start:]: r["phase"] = "h2h_tab"
        phase_start = len(all_sofa_responses)

        # Klik Odds tab
        logging.info("=== KLIK ODDS TAB ===")
        for sel in ["a[href*='odds']", "button:has-text('Odds')", "a:has-text('Odds')"]:
            try:
                el = await page.wait_for_selector(sel, timeout=4000)
                if el:
                    await el.click()
                    logging.info(f"  Klik: {sel}")
                    break
            except Exception:
                pass
        await asyncio.sleep(8)
        for r in all_sofa_responses[phase_start:]: r["phase"] = "odds_tab"

        page.remove_listener("response", on_resp)
        await browser.close()

    return all_sofa_responses


def main():
    responses = asyncio.run(_run())

    for phase in ["event_load", "h2h_tab", "odds_tab"]:
        rs = [r for r in responses if r["phase"] == phase]
        # Filter non-asset sofascore
        api = [r for r in rs if "/api/v1/" in r["url"]]
        print(f"\n=== Phase: {phase} ({len(api)} API responses) ===")
        for r in api:
            path = urlparse(r["url"]).path
            is_json = r["body"].lstrip().startswith("{") or r["body"].lstrip().startswith("[")
            tag = "JSON" if is_json else "TEXT"
            print(f"  [{r['status']}][{tag}][{r['size']:6d}b] {path}")
            if is_json and r["status"] == 200:
                try:
                    d = json.loads(r["body"])
                    print(f"           keys={list(d.keys())[:6]}")
                except Exception:
                    pass


if __name__ == "__main__":
    main()
