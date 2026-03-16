#!/usr/bin/env python3
"""
extract_whoscored_ids.py
Extract WhoScored team IDs dari league standings pages.

Usage:
  venv/bin/python extract_whoscored_ids.py "La Liga"
  venv/bin/python extract_whoscored_ids.py --all
  venv/bin/python extract_whoscored_ids.py --url "https://www.whoscored.com/..."
  venv/bin/python extract_whoscored_ids.py --list
  venv/bin/python extract_whoscored_ids.py --headless false
  venv/bin/python extract_whoscored_ids.py --delay 3
"""
import argparse
import asyncio
import sys
import traceback

from playwright.async_api import async_playwright

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"

CONSENT_SELECTORS = [
    "button:has-text('Accept All')",
    "button:has-text('Accept all')",
    "button:has-text('Accept Cookies')",
    "#CybotCookiebotDialogBodyButtonAccept",
    ".cookie-accept",
]

# None = URL belum diverifikasi, akan di-skip otomatis
LEAGUE_URLS: dict[str, str | None] = {
    # England
    "Premier League":           "https://www.whoscored.com/regions/252/tournaments/2/england-premier-league",
    "Championship":             "https://www.whoscored.com/regions/252/tournaments/7/england-championship",
    "League One":               "https://www.whoscored.com/regions/252/tournaments/8/england-league-one",
    "League Two":               "https://www.whoscored.com/regions/252/tournaments/9/england-league-two",
    # Top 5 Europe
    "La Liga":                  "https://www.whoscored.com/regions/206/tournaments/4/spain-primera-division",
    "Bundesliga":               "https://www.whoscored.com/regions/81/tournaments/3/germany-bundesliga",
    "Serie A":                  "https://www.whoscored.com/regions/108/tournaments/5/italy-serie-a",
    "Ligue 1":                  "https://www.whoscored.com/regions/74/tournaments/22/france-ligue-1",
    # Europe other
    "Eredivisie":               "https://www.whoscored.com/regions/155/tournaments/13/netherlands-eredivisie",
    "Primeira Liga":            "https://www.whoscored.com/regions/177/tournaments/21/seasons/10774/stages/24568/show/portugal-liga-2025-2026",
    "Süper Lig":                "https://www.whoscored.com/regions/225/tournaments/17/turkey-super-lig",
    "Scottish Premiership":     "https://www.whoscored.com/regions/253/tournaments/20/seasons/10760/scotland-premiership",
    "Pro League":               "https://www.whoscored.com/regions/38/tournaments/18/belgium-first-division-a",
    # Americas
    "MLS":                      "https://www.whoscored.com/regions/233/tournaments/85/united-states-mls",
    "Brasileirão Série A":      "https://www.whoscored.com/regions/31/tournaments/95/brazil-serie-a",
    "Liga Profesional":         "https://www.whoscored.com/regions/11/tournaments/68/argentina-primera-division",
    "Liga MX":                  "https://www.whoscored.com/regions/142/tournaments/103/seasons/10736/stages/24504/show/mexico-liga-mx-2025-2026",
    # Asia / Oceania
    "J1 League":                "https://www.whoscored.com/regions/110/tournaments/150/seasons/9931/stages/22804/show/japan-j-league-2024",
    "K League 1":               "https://www.whoscored.com/regions/260/tournaments/387/seasons/10589/stages/24054/show/south-korea-k-league-1-2025",
    "Saudi Pro League":         "https://www.whoscored.com/regions/194/tournaments/282/seasons/10887/stages/24760/show/saudi-arabia-pro-league-2025-2026",
    "Chinese Super League":     "https://www.whoscored.com/regions/45/tournaments/162/seasons/9984/stages/22919/show/china-super-league-2024",
    "A-League Men":             "https://www.whoscored.com/regions/14/tournaments/194/seasons/10863/stages/24719/show/australia-a-league-2025-2026",
    "Liga 1":                   "https://www.whoscored.com/regions/103/tournaments/318/indonesia-liga-1",
    # TODO — URL belum diverifikasi
    "La Liga 2":                None,
    "2. Bundesliga":            None,
    "3. Liga":                  None,
    "Serie B":                  None,
    "Ligue 2":                  None,
    "Eerste Divisie":           None,
    "Liga Portugal 2":          None,
    "TFF First League":         None,
    "Scottish Championship":    None,
    "Austrian Bundesliga":      None,
    "Swiss Super League":       None,
    "Greek Super League":       None,
    "Ekstraklasa":              None,
    "Fortuna Liga":             None,
    "Romanian Superliga":       None,
    "SuperLiga":                None,
    "HNL":                      None,
    "Russian Premier League":   None,
    "Danish Superliga":         None,
    "Allsvenskan":              None,
    "Eliteserien":              None,
    "J2 League":                None,
    "Thai League 1":            None,
    "ISL":                      None,
    "AFC Champions League Elite": None,
    "Liga BetPlay":             None,
    "Chilean Primera División": None,
    "Uruguayan Primera":        None,
}

JS_EXTRACT = """
() => {
    const links = [];
    document.querySelectorAll('a[href*="/teams/"]').forEach(a => {
        const m = a.href.match(/\\/teams\\/(\\d+)\\/show\\/([^/?#]+)/);
        if (m) {
            links.push({ id: parseInt(m[1]), slug: m[2], text: a.textContent.trim() });
        }
    });
    const seen = new Set();
    return links.filter(l => {
        if (seen.has(l.id)) return false;
        seen.add(l.id);
        return true;
    });
}
"""


async def _handle_consent(page) -> None:
    for sel in CONSENT_SELECTORS:
        try:
            btn = page.locator(sel)
            if await btn.count() > 0:
                await btn.first.click(timeout=3_000)
                print("  [consent] clicked:", sel)
                await asyncio.sleep(1)
                return
        except Exception:
            pass


async def _warm_up(page) -> None:
    print("Warming up homepage...")
    try:
        await page.goto(
            "https://www.whoscored.com/",
            wait_until="domcontentloaded",
            timeout=30_000,
        )
        await asyncio.sleep(3)
        await _handle_consent(page)
    except Exception as e:
        print(f"  [warmup] warning: {e}")


async def _scrape_league(page, name: str, url: str) -> list[dict]:
    """Navigate to league page and extract team IDs. Returns list of team dicts."""
    print(f"\n{'='*60}")
    print(f"LEAGUE: {name}")
    print(f"URL: {url}")
    print("=" * 60)
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await asyncio.sleep(5)
        print(f"Title: {await page.title()}")
    except Exception as e:
        print(f"  [ERROR] navigation failed: {e}")
        return []

    try:
        teams: list[dict] = await page.evaluate(JS_EXTRACT)
    except Exception as e:
        print(f"  [ERROR] JS evaluation failed: {e}")
        return []

    return teams


def _print_results(name: str, url: str, teams: list[dict]) -> None:
    if not teams:
        print(f"  [WARNING] 0 teams found for '{name}'")
        return

    print(f"\nScraped: {len(teams)} teams")
    print("\n--- Python dict (paste ke WHOSCORED_TEAMS) ---")
    print(f"    # {name}")
    for t in sorted(teams, key=lambda x: x["text"]):
        text = t["text"]
        team_id = t["id"]
        slug = t["slug"]
        # pad name for alignment (up to 35 chars)
        padded = f'"{text}":'.ljust(36)
        print(f'    {padded} ({team_id:>6},  "{slug}"),')


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Extract WhoScored team IDs from league standings pages."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("league", nargs="?", help="League name (e.g. 'La Liga')")
    group.add_argument("--all", action="store_true", help="Scrape all known leagues")
    group.add_argument("--url", metavar="URL", help="Arbitrary WhoScored URL")
    group.add_argument("--list", action="store_true", help="List available leagues")
    parser.add_argument(
        "--headless",
        default="true",
        choices=["true", "false"],
        help="Run browser headless (default: true)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=5.0,
        metavar="SECS",
        help="Delay between leagues in seconds (default: 5)",
    )
    args = parser.parse_args()

    # --list
    if args.list:
        known = [(n, u) for n, u in LEAGUE_URLS.items() if u is not None]
        todo = [(n, u) for n, u in LEAGUE_URLS.items() if u is None]
        print(f"\nKnown leagues ({len(known)}):")
        for n, _ in known:
            print(f"  {n}")
        print(f"\nTODO (URL unknown) ({len(todo)}):")
        for n, _ in todo:
            print(f"  {n}")
        sys.exit(0)

    # Build list of (name, url) to scrape
    targets: list[tuple[str, str]] = []

    if args.url:
        targets = [("Custom", args.url)]
    elif args.all:
        skipped = []
        for name, url in LEAGUE_URLS.items():
            if url is None:
                skipped.append(name)
            else:
                targets.append((name, url))
        if skipped:
            print(f"Skipping {len(skipped)} TODO leagues: {', '.join(skipped)}")
    elif args.league:
        # Case-insensitive lookup
        matched = None
        for name, url in LEAGUE_URLS.items():
            if name.lower() == args.league.lower():
                matched = (name, url)
                break
        if matched is None:
            print(f"[ERROR] League '{args.league}' not found. Use --list to see available leagues.")
            sys.exit(1)
        name, url = matched
        if url is None:
            print(f"[ERROR] URL for '{name}' is not yet known (TODO). Use --url to provide it manually.")
            sys.exit(1)
        targets = [(name, url)]
    else:
        parser.print_help()
        sys.exit(0)

    headless = args.headless != "false"
    results: dict[str, list[dict]] = {}
    failed: list[str] = []

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=headless)
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 768},
            locale="en-US",
        )
        page = await context.new_page()
        await _warm_up(page)

        for i, (name, url) in enumerate(targets):
            try:
                teams = await _scrape_league(page, name, url)
                _print_results(name, url, teams)
                results[name] = teams
                if not teams:
                    failed.append(name)
            except Exception:
                print(f"  [ERROR] unexpected exception for '{name}':")
                traceback.print_exc()
                failed.append(name)

            if i < len(targets) - 1:
                print(f"\n[delay {args.delay}s]")
                await asyncio.sleep(args.delay)

        await browser.close()

    # Summary
    succeeded = [n for n in results if results[n]]
    print(f"\n{'='*60}")
    print("SUMMARY")
    print("=" * 60)
    print(f"  Berhasil : {len(succeeded)}")
    print(f"  Gagal    : {len(failed)}")
    skipped_count = sum(1 for u in LEAGUE_URLS.values() if u is None)
    if args.all:
        print(f"  Dilewati (TODO): {skipped_count}")
    if failed:
        print(f"  Liga gagal: {', '.join(failed)}")


if __name__ == "__main__":
    asyncio.run(main())
