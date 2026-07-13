#!/usr/bin/env python3
"""
Debug script: print semua marketGroup names dari Sofascore odds API.
Usage: venv/bin/python debug_sofascore_odds.py <sofascore_event_id>
       venv/bin/python debug_sofascore_odds.py  # auto-pick dari DB
"""
import sys
import asyncio
import json

SOFASCORE_WWW = "https://www.sofascore.com"


async def debug_odds(event_id: int):
    from playwright.async_api import async_playwright

    url = f"{SOFASCORE_WWW}/api/v1/event/{event_id}/odds/1/all"

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
            viewport={"width": 1280, "height": 900},
            locale="en-US",
        )
        page = await context.new_page()
        try:
            print(f"[1] Warm-up homepage...")
            await page.goto(SOFASCORE_WWW, wait_until="commit", timeout=90000)
            await asyncio.sleep(2)

            print(f"[2] Navigate ke match page (event {event_id})...")
            await page.goto(
                f"{SOFASCORE_WWW}/event/{event_id}",
                wait_until="commit",
                timeout=60000,
            )
            await asyncio.sleep(3)

            print(f"[3] Fetch odds dari: {url}")
            data = await page.evaluate(f"""
                async () => {{
                    try {{
                        const r = await fetch("{url}", {{
                            headers: {{ "Accept": "application/json" }},
                            credentials: "include"
                        }});
                        if (!r.ok) return {{ _status: r.status, _statusText: r.statusText }};
                        return await r.json();
                    }} catch(e) {{
                        return {{ _error: e.message }};
                    }}
                }}
            """)

            if not data:
                print("ERROR: No data returned")
                return
            if "_status" in data:
                print(f"ERROR: HTTP {data['_status']} {data.get('_statusText', '')}")
                return
            if "_error" in data:
                print(f"ERROR: {data['_error']}")
                return

            markets = data.get("markets", [])
            print(f"\n{'='*60}")
            print(f"Total markets returned: {len(markets)}")
            print(f"{'='*60}\n")

            print("── All marketGroup names & periods ──")
            for m in markets:
                grp    = m.get("marketGroup", "<none>")
                period = m.get("marketPeriod", "<none>")
                n_ch   = len(m.get("choices", []))
                print(f"  {grp!r:45s}  period={period!r}  choices={n_ch}")

            # Print raw JSON for markets that might be totals
            print("\n── Possible totals markets (full JSON) ──")
            keywords = ("over", "under", "goal", "total")
            found = False
            for m in markets:
                grp_lo = m.get("marketGroup", "").lower()
                if any(kw in grp_lo for kw in keywords):
                    found = True
                    print(json.dumps(m, indent=2))
                    print()
            if not found:
                print("  (none found)")

        finally:
            await browser.close()


def main():
    if len(sys.argv) > 1:
        event_id = int(sys.argv[1])
    else:
        # Auto-pick dari DB: ambil match upcoming yang punya sofascore_event_id
        import os
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from backend.models.database import SessionLocal, MatchLineup, Match
        db = SessionLocal()
        try:
            row = (
                db.query(MatchLineup.sofascore_event_id, Match.home_team, Match.away_team)
                .join(Match, Match.id == MatchLineup.match_id)
                .filter(MatchLineup.sofascore_event_id.isnot(None))
                .order_by(Match.match_date.desc())
                .first()
            )
            if not row:
                print("Tidak ada match dengan sofascore_event_id di DB")
                return
            event_id = row.sofascore_event_id
            print(f"Auto-picked: {row.home_team} vs {row.away_team}  (event_id={event_id})")
        finally:
            db.close()

    asyncio.run(debug_odds(event_id))


if __name__ == "__main__":
    main()
