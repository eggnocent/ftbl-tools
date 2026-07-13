"""
Test: apakah Sofascore bisa diintercept seperti WhoScored?
Metode identik: Playwright buka halaman → tangkap semua AJAX response → lihat endpoint.

Target: cari endpoint yang kasih data tim (lineup, odds, stats, H2H).

Run: venv/bin/python -u test_sofascore_intercept.py
"""

import asyncio
import json
import logging
import sys
import time
from urllib.parse import urlparse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=[logging.StreamHandler(sys.stdout)])

_SOFA_BASE  = "https://www.sofascore.com"
_API_BASE   = "https://api.sofascore.com"
_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"

# Event ID dari DB (match yang sudah punya sofascore_event_id)
_TEST_EVENT_ID = 15526122   # match_id=22338


async def _run() -> dict:
    from playwright.async_api import async_playwright

    captured = []
    skip_ext  = (".js", ".css", ".png", ".jpg", ".gif", ".woff", ".woff2", ".ico", ".svg", ".webp", ".mp4")
    skip_hosts = ("googletagmanager", "google-analytics", "facebook", "doubleclick",
                  "criteo", "amazon-adsystem", "prebid", "pubmatic", "rubiconproject",
                  "openx", "twitter", "tiktok", "snapchat", "lotame")

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            user_agent=_UA,
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await context.new_page()

        # ── Interceptor sebelum navigasi apapun ──
        async def on_response(response):
            url = response.url
            if any(url.lower().endswith(ext) for ext in skip_ext):
                return
            if any(h in url for h in skip_hosts):
                return
            if "sofascore" not in url:
                return
            try:
                status = response.status
                ct     = response.headers.get("content-type", "")
                body   = await response.body()
                text   = body.decode("utf-8", errors="replace")
                captured.append({
                    "url": url, "status": status,
                    "ct": ct, "size": len(body), "body": text,
                })
            except Exception:
                pass

        page.on("response", on_response)

        # ── Warm-up: homepage Sofascore ──
        logging.info(f"[TEST] Warm-up: https://www.sofascore.com/ ...")
        await page.goto(_SOFA_BASE + "/", wait_until="load", timeout=60_000)
        logging.info(f"[TEST] Homepage title: {await page.title()}")
        captured_before = len(captured)
        logging.info(f"[TEST] Captured during homepage: {captured_before} responses")

        # Reset — hanya mau lihat dari halaman match
        captured.clear()

        # ── Navigate ke halaman match ──
        # URL format Sofascore: /football/{sport-slug}/{event_id}
        # atau lewat /event/{id}
        match_url = f"{_SOFA_BASE}/event/{_TEST_EVENT_ID}"
        logging.info(f"[TEST] Navigate ke match page: {match_url}")
        try:
            await page.goto(match_url, wait_until="domcontentloaded", timeout=30_000)
            logging.info(f"[TEST] Match page title: {await page.title()}")
        except Exception as e:
            logging.warning(f"[TEST] Navigate gagal: {e}")

        # Tunggu AJAX selesai (max 12 detik)
        await asyncio.sleep(12)
        page.remove_listener("response", on_response)
        await browser.close()

    return captured


def main():
    print("\n=== Intercept semua Sofascore AJAX saat load match page ===")
    t0 = time.time()
    captured = asyncio.run(_run())
    print(f"\n  Selesai {time.time()-t0:.1f}s — {len(captured)} responses dari sofascore.com\n")

    # Pisahkan: api.sofascore.com vs www.sofascore.com
    api_responses  = [r for r in captured if "api.sofascore.com" in r["url"]]
    www_responses  = [r for r in captured if "www.sofascore.com" in r["url"]]
    cdn_responses  = [r for r in captured if "api.sofascore.com" not in r["url"] and "www.sofascore.com" not in r["url"]]

    print(f"=== api.sofascore.com ({len(api_responses)}) ===")
    for r in api_responses:
        path = urlparse(r["url"]).path
        is_json = r["body"].lstrip().startswith("{") or r["body"].lstrip().startswith("[")
        tag = "JSON" if is_json else "HTML" if "<html" in r["body"][:50].lower() else "TEXT"
        print(f"  [{r['status']}][{tag}][{r['size']:6d}b] {path}")
        if is_json and r["status"] == 200:
            try:
                data = json.loads(r["body"])
                if isinstance(data, dict):
                    print(f"           keys={list(data.keys())[:8]}")
            except Exception:
                pass

    print(f"\n=== www.sofascore.com non-asset ({len(www_responses)}) ===")
    for r in www_responses:
        path = urlparse(r["url"]).path[:80]
        is_json = r["body"].lstrip().startswith("{") or r["body"].lstrip().startswith("[")
        tag = "JSON" if is_json else "HTML"
        print(f"  [{r['status']}][{tag}][{r['size']:6d}b] {path}")

    # Deep inspect kritis: lineups, event, odds, statistics
    critical_paths = [
        f"/api/v1/event/{_TEST_EVENT_ID}",
        f"/api/v1/event/{_TEST_EVENT_ID}/lineups",
        f"/api/v1/event/{_TEST_EVENT_ID}/odds/1/all",
        f"/api/v1/event/{_TEST_EVENT_ID}/odds/1/featured",
        f"/api/v1/event/{_TEST_EVENT_ID}/statistics",
        f"/api/v1/event/{_TEST_EVENT_ID}/average-positions",
        f"/api/v1/event/{_TEST_EVENT_ID}/pregame-form",
    ]
    print(f"\n=== Deep inspect endpoint kritis ===")
    all_ws = [r for r in captured if "sofascore" in r["url"]]
    for target in critical_paths:
        match_r = next((r for r in all_ws if urlparse(r["url"]).path == target and r["status"] == 200), None)
        if not match_r:
            print(f"\n── {target}: TIDAK TER-CAPTURE")
            continue
        print(f"\n── {target}  [{match_r['status']}] {match_r['size']}b")
        try:
            data = json.loads(match_r["body"])
            if isinstance(data, dict):
                print(f"   top-level keys: {list(data.keys())}")
                for k, v in data.items():
                    if isinstance(v, dict):
                        print(f"   {k}: dict keys={list(v.keys())[:6]}")
                    elif isinstance(v, list):
                        print(f"   {k}: list[{len(v)}]" + (f" sample[0] keys={list(v[0].keys())[:6]}" if v and isinstance(v[0], dict) else ""))
                    else:
                        print(f"   {k}: {str(v)[:80]}")
        except Exception as e:
            print(f"   parse error: {e}")

    # Ringkasan status
    print(f"\n=== Status summary ===")
    from collections import Counter
    statuses = Counter(r["status"] for r in captured)
    for s, cnt in sorted(statuses.items()):
        print(f"  HTTP {s}: {cnt}x")


if __name__ == "__main__":
    main()
