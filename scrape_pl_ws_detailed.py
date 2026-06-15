"""
Scrape WhoScored Detailed team stats for Premier League 2025/26.
Output: whoscored_detailed_pl_2526.json

Run:
    venv/bin/python -u scrape_pl_ws_detailed.py [--mode MODE] [--scope SCOPE] \
        [--force-refresh] [--competition COMP]

PL 2025/26: region=252, tournament=2, season=10743, stage=24533

Modes:
  full_scrape           Scrape everything (ignore cache)
  scrape_missing_only   Skip cached OK combinations (DEFAULT)
  scrape_failed_only    Only retry FAILED/EMPTY combinations
  scrape_home_away_only Skip Overall, only scrape Home/Away
  critical_first        Priority categories first, then rest
  refresh_failed        Alias for scrape_failed_only
  refresh_missing       Alias for scrape_missing_only

Cache: ws_cache/eng.1_2025-2026.json (per-combination, immediate write)

Note on existing checkpoint files:
    Old per-scope checkpoint files (whoscored_detailed_pl_2526_{scope}.json)
    are NOT auto-migrated — they store normalized long-format records, not raw
    team data per combination. Run --mode full_scrape to rebuild from scratch.
"""

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

_ROOT = Path(__file__).parent
sys.path.insert(0, str(_ROOT))

OUTPUT = _ROOT / "whoscored_detailed_pl_2526.json"

# ─── Competition registry ─────────────────────────────────────────────────────
# Extend this dict to support other competitions via --competition flag.
_COMPETITION_CONFIG: dict[str, dict] = {
    "eng.1": {
        "stage_id":       24533,
        "region_id":      252,
        "tournament_id":  2,
        "season_id":      10743,
        "competition":    "Premier League",
        "season":         "2025-2026",
    },
    "ger.1": {
        "stage_id":       24478,
        "region_id":      81,
        "tournament_id":  3,
        "season_id":      10720,
        "competition":    "Bundesliga",
        "season":         "2025-2026",
    },
    "esp.1": {
        "stage_id":       24622,
        "region_id":      206,
        "tournament_id":  4,
        "season_id":      10803,
        "competition":    "La Liga",
        "season":         "2025-2026",
    },
    "ita.1": {
        "stage_id":       24500,
        "region_id":      108,
        "tournament_id":  5,
        "season_id":      10732,
        "competition":    "Serie A",
        "season":         "2025-2026",
    },
}

_VALID_MODES = [
    "full_scrape",
    "scrape_missing_only",
    "scrape_failed_only",
    "scrape_home_away_only",
    "critical_first",
    "refresh_failed",
    "refresh_missing",
]


# ─── Audit printer ────────────────────────────────────────────────────────────

def print_scraper_audit(audit: dict, competition: str, season: str) -> None:
    s  = audit.get("summary", {})
    label = f"{competition} {season}"
    bar   = "─" * max(0, 47 - len(label))
    print(f"\n─── Audit ({label}) {bar}")
    print(f"  Total combinations expected:  {s.get('total_combinations_expected', 0)}")
    print(f"  Skipped by cache:             {s.get('skipped_by_cache', 0)}")
    print(f"  Scraped success:              {s.get('scraped_success', 0)}")
    print(f"  Scraped failed:               {s.get('scraped_failed', 0)}")
    elapsed = s.get('elapsed_seconds', 0)
    print(f"  Elapsed:                      {elapsed:.0f}s")
    avg = s.get('avg_request_seconds', 0)
    print(f"  Avg per request:              {avg:.1f}s")
    print(f"  Concurrency used:             {s.get('concurrency_used', 1)}")
    saved = s.get('estimated_time_saved_seconds', 0)
    print(f"  Estimated time saved:         {saved:.0f}s (cache hits)")
    print(f"{'─' * 58}")


def print_adapter_audit(audit: dict, source: str = "adapter") -> None:
    """Print adapter-style audit (from WhoScoredDetailedAdapter or embedded in scraper audit)."""
    s = audit.get("summary", {})
    if not s:
        # Try adapter_summary nested key
        s = audit.get("adapter_summary", {})
    if not s:
        return
    print(f"\n─── Audit Summary ({source}) {'─' * max(0, 38 - len(source))}")
    print(f"  Combinations:  {s.get('total_combinations', 0)}")
    print(f"  OK:            {s.get('ok', 0)}")
    print(f"  Empty:         {s.get('empty', 0)}")
    print(f"  Failed:        {s.get('failed', 0)}")
    print(f"  OK rate:       {s.get('ok_rate', 0):.1%}")
    print(f"  OK team rows:  {s.get('ok_team_rows', 0)}")
    print(f"  Categories:    {s.get('n_categories', 0)}")
    print(f"  Scopes:        {s.get('scopes', [])}")

    tpc = audit.get("teams_per_category_overall", {})
    if tpc:
        print("\n─── Teams per category (Overall scope) ──────────")
        for cat, n in sorted(tpc.items()):
            print(f"  {cat:<25} {n}")

    errors = audit.get("errors", [])
    if errors:
        print(f"\n─── Errors ({len(errors)} shown) ─────────────────────")
        for e in errors[:10]:
            print(
                f"  [{e['status']}] {e['scope']}/{e['category']}/{e['subfilter']}"
                f"/{e['rate_mode']}: {e.get('error', '')}"
            )
    print("────────────────────────────────────────────────\n")


# ─── Main ─────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Scrape WhoScored Detailed team stats with cache-aware resume.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Modes:
  full_scrape           Scrape everything (ignore cache)
  scrape_missing_only   Skip cached OK combinations (DEFAULT)
  scrape_failed_only    Only retry FAILED/EMPTY combinations
  scrape_home_away_only Skip Overall, only scrape Home/Away
  critical_first        Priority categories first, then rest
  refresh_failed        Alias for scrape_failed_only
  refresh_missing       Alias for scrape_missing_only

Examples:
  venv/bin/python -u scrape_pl_ws_detailed.py
  venv/bin/python -u scrape_pl_ws_detailed.py --mode full_scrape
  venv/bin/python -u scrape_pl_ws_detailed.py --mode scrape_home_away_only
  venv/bin/python -u scrape_pl_ws_detailed.py --mode refresh_failed --competition eng.1
  venv/bin/python -u scrape_pl_ws_detailed.py --scope Overall
  venv/bin/python -u scrape_pl_ws_detailed.py --force-refresh
        """,
    )
    parser.add_argument(
        "--mode",
        choices=_VALID_MODES,
        default="scrape_missing_only",
        help="Scrape mode (default: scrape_missing_only)",
    )
    parser.add_argument(
        "--scope",
        choices=["Overall", "Home", "Away"],
        default=None,
        help="Restrict to a single venue scope (overrides mode's scope logic)",
    )
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        default=False,
        help="Ignore cache; re-scrape all combinations",
    )
    parser.add_argument(
        "--competition",
        default="eng.1",
        help="Competition ID (default: eng.1 = Premier League)",
    )
    args = parser.parse_args()

    # Validate competition
    if args.competition not in _COMPETITION_CONFIG:
        logger.error(
            f"Unknown competition '{args.competition}'. "
            f"Available: {list(_COMPETITION_CONFIG.keys())}"
        )
        return 1

    cfg = _COMPETITION_CONFIG[args.competition]

    # Resolve scopes: --scope overrides mode, otherwise mode logic applies
    if args.scope:
        scopes: tuple[str, ...] = (args.scope,)
    elif args.mode == "scrape_home_away_only":
        scopes = ("Home", "Away")
    else:
        scopes = ("Overall", "Home", "Away")

    # Import after sys.path setup
    from backend.scraper.whoscored_detailed import WhoScoredDetailedScraper

    scraper = WhoScoredDetailedScraper(
        stage_id=cfg["stage_id"],
        region_id=cfg["region_id"],
        tournament_id=cfg["tournament_id"],
        season_id=cfg["season_id"],
        competition=cfg["competition"],
        competition_id=args.competition,
        season=cfg["season"],
        scopes=scopes,
    )

    cache_entries = len(scraper.load_cache())
    logger.info(
        f"Cache file: {scraper.cache_file} "
        f"(exists={scraper.cache_file.exists()}, entries={cache_entries})"
    )

    try:
        result = scraper.scrape(
            mode=args.mode,
            force_refresh=args.force_refresh,
            close_after=True,
        )
    except Exception as exc:
        logger.error(f"Scrape failed: {exc}", exc_info=True)
        return 1

    # Print audit tables
    print_scraper_audit(
        result.get("audit", {}),
        competition=cfg["competition"],
        season=cfg["season"],
    )
    # Print full adapter-style audit for coverage details
    print_adapter_audit(
        result.get("audit", {}),
        source=f"{args.competition} {cfg['season']}",
    )

    # Save output file
    ok_count  = result.get("audit", {}).get("summary", {}).get("scraped_success", 0)
    n_records = len(result.get("raw_records", []))

    with OUTPUT.open("w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    logger.info(
        f"Saved result ({ok_count} OK combos, {n_records} team-level records) → {OUTPUT}"
    )

    return 0


if __name__ == "__main__":
    sys.exit(main())
