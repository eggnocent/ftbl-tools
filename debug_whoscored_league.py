"""
Debug: scrape WhoScored league page untuk:
1. Daftar semua tim + ID + slug
2. Lihat data xG yang tersedia

Jalankan: venv/bin/python debug_whoscored_league.py
"""
import asyncio
import re
from playwright.async_api import async_playwright

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"

LEAGUES = {
    "Championship": "https://www.whoscored.com/regions/252/tournaments/7/seasons/10784/stages/24580/show/england-championship-2025-2026",
    "League One":   "https://www.whoscored.com/regions/252/tournaments/8/england-league-one",
    "League Two":   "https://www.whoscored.com/regions/252/tournaments/9/england-league-two",
}

async def scrape_league(page, name, url):
    print(f"\n{'='*60}")
    print(f"LEAGUE: {name}")
    print(f"URL: {url}")
    print('='*60)

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await asyncio.sleep(5)
        print(f"Title: {await page.title()}")
    except Exception as e:
        print(f"ERROR navigating: {e}")
        return

    # 1. Cari semua team links
    team_links = await page.evaluate("""
        () => {
            const links = [];
            document.querySelectorAll('a[href*="/teams/"]').forEach(a => {
                const m = a.href.match(/\/teams\/(\d+)\/show\/([^/?#]+)/);
                if (m) {
                    links.push({
                        id: parseInt(m[1]),
                        slug: m[2],
                        text: a.textContent.trim(),
                        href: a.href
                    });
                }
            });
            // deduplicate by id
            const seen = new Set();
            return links.filter(l => {
                if (seen.has(l.id)) return false;
                seen.add(l.id);
                return true;
            });
        }
    """)

    print(f"\n--- TEAMS ({len(team_links)}) ---")
    for t in sorted(team_links, key=lambda x: x['text']):
        print(f"  \"{t['text']}\": ({t['id']}, \"{t['slug']}\"),")

    # 2. Lihat tabel statistik — cari xG
    tables = await page.evaluate("""
        () => {
            const result = [];
            document.querySelectorAll('table').forEach((tbl, i) => {
                const headers = Array.from(tbl.querySelectorAll('th')).map(th => th.textContent.trim()).filter(h => h);
                if (headers.length > 0) {
                    result.push({
                        index: i,
                        id: tbl.id,
                        headers: headers.slice(0, 20)
                    });
                }
            });
            return result;
        }
    """)

    print(f"\n--- TABLES ({len(tables)}) ---")
    for t in tables:
        has_xg = any('xg' in h.lower() or 'expected' in h.lower() for h in t['headers'])
        marker = " *** xG FOUND ***" if has_xg else ""
        print(f"  Table #{t['index']} id={t['id']}{marker}")
        print(f"    Headers: {t['headers']}")

    # 3. Cari elemen dengan kata xG
    xg_elements = await page.evaluate("""
        () => {
            const result = [];
            const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            let node;
            while (node = walker.nextNode()) {
                if (/xg|expected goal/i.test(node.textContent)) {
                    const parent = node.parentElement;
                    result.push({
                        text: node.textContent.trim().substring(0, 100),
                        tag: parent ? parent.tagName : '',
                        id: parent ? parent.id : '',
                        className: parent ? parent.className.substring(0, 50) : ''
                    });
                }
            }
            return result.slice(0, 20);
        }
    """)

    print(f"\n--- xG ELEMENTS ({len(xg_elements)}) ---")
    for el in xg_elements:
        print(f"  <{el['tag']} id='{el['id']}' class='{el['className']}'> {el['text']}")

    # 4. Screenshot untuk lihat visual
    await page.screenshot(path=f"/tmp/whoscored_{name.replace(' ', '_').lower()}.png")
    print(f"\nScreenshot saved: /tmp/whoscored_{name.replace(' ', '_').lower()}.png")


async def main():
    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 768},
            locale="en-US",
        )
        page = await context.new_page()

        # Warm-up
        print("Warming up...")
        try:
            await page.goto("https://www.whoscored.com/", wait_until="domcontentloaded", timeout=30_000)
            await asyncio.sleep(3)
        except Exception as e:
            print(f"Warmup: {e}")

        for name, url in LEAGUES.items():
            await scrape_league(page, name, url)
            await asyncio.sleep(5)

        await browser.close()

asyncio.run(main())
