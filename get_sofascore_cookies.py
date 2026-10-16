"""
Buka Sofascore di browser nyata, tunggu user solve challenge, lalu simpan cookies.

Run di mesin dengan GUI:
    venv/bin/python get_sofascore_cookies.py

Setelah browser terbuka:
1. Lewati challenge Cloudflare/Turnstile kalau ada.
2. Navigasi ke https://www.sofascore.com/event/15526122 untuk memastikan data match muncul.
3. Tutup browser.

Cookies tersimpan di: ./sofascore_cookies.json
Gunakan saat scrape: export SOFASCORE_COOKIES=/path/ke/sofascore_cookies.json
"""
import asyncio
import json
import logging
import sys
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])

OUTPUT = "sofascore_cookies.json"


async def main():
    from patchright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False, channel="chrome")
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await context.new_page()

        print("\nMembuka event Sofascore di browser nyata.")
        print("Lewati/close challenge kalau muncul.")
        await page.goto("https://www.sofascore.com/event/15526122", wait_until="networkidle", timeout=120_000)

        print("\nBrowser terbuka. Pastikan data match muncul.")
        print("Cookies akan disimpan otomatis dalam 90 detik...")
        await asyncio.sleep(90)

        cookies = await context.cookies()
        with open(OUTPUT, "w") as f:
            json.dump(cookies, f, indent=2)

        print(f"\nSaved {len(cookies)} cookies to {OUTPUT}")
        print(f"Gunakan: export SOFASCORE_COOKIES=$(pwd)/{OUTPUT}")

        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
