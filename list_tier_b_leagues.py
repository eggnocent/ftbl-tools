"""List tier B leagues with Sofascore tournament IDs."""
import sys
import json

sys.path.insert(0, "/home/egnooc/Documents/footballTools")

from backend.scraper.espn import TIER_B_LEAGUES
from backend.scraper.sofascore import LEAGUES as SOFASCORE_LEAGUES


def main():
    results = []
    for league in TIER_B_LEAGUES:
        tid = SOFASCORE_LEAGUES.get(league)
        results.append({
            "league": league,
            "sofascore_tournament_id": tid,
        })

    for r in results:
        print(f"{r['league']}: {r['sofascore_tournament_id']}")

    print(f"\nTotal tier B leagues: {len(results)}")


if __name__ == "__main__":
    main()
