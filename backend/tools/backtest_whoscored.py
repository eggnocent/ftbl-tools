"""
CLI runner for WhoScored Diagnostic Backtest.

Usage:
    python -m backend.tools.backtest_whoscored --league bundesliga --season 2025-2026
    python -m backend.tools.backtest_whoscored --league bundesliga --season 2025-2026 --out report.json
    python -m backend.tools.backtest_whoscored --league bundesliga --season 2025-2026 --alpha 0.30

All results are BACKFILL_DIAGNOSTIC_ONLY (full-season leaky data).
LLM is never called.
Production DB/predictions are never modified.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

_ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(_ROOT))

_LEAGUE_DISPLAY: dict[str, str] = {
    "bundesliga":     "Bundesliga",
    "premier league": "Premier League",
    "la liga":        "La Liga",
    "serie a":        "Serie A",
    "ligue 1":        "Ligue 1",
}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="WhoScored diagnostic backtest — no LLM, no production writes",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m backend.tools.backtest_whoscored --league bundesliga --season 2025-2026
  python -m backend.tools.backtest_whoscored --league bundesliga --season 2025-2026 --alpha 0.30
  python -m backend.tools.backtest_whoscored --league bundesliga --season 2025-2026 --out bt_bundesliga.json
        """,
    )
    parser.add_argument("--league",  required=True, help="League name (e.g. bundesliga)")
    parser.add_argument("--season",  required=True, help="Season (e.g. 2025-2026)")
    parser.add_argument("--alpha",   type=float, default=0.25,
                        help="WhoScored blend alpha (default 0.25)")
    parser.add_argument("--out",     default=None,
                        help="JSON output path (default: ws_cache/backtest_{league}_{season}.json)")
    args = parser.parse_args()

    # Normalise league
    league_lower = args.league.strip().lower()
    league_display = _LEAGUE_DISPLAY.get(league_lower, args.league.title())

    from backend.core.eval.whoscored_backtest import (
        BacktestConfig, run_backtest, format_report, run_to_dict
    )
    from backend.models.database import SessionLocal

    config = BacktestConfig(
        league=league_display,
        season=args.season,
        ws_blend_alpha=args.alpha,
    )

    logger.info(f"Starting backtest: {config.league} {config.season} α={config.ws_blend_alpha}")
    logger.info(f"WS cache: {config.cache_path}")

    db = SessionLocal()
    try:
        run = run_backtest(config, db)
    finally:
        db.close()

    # Print report
    print()
    print(format_report(run))

    # Save JSON
    out_path = Path(args.out) if args.out else (
        _ROOT / "ws_cache" / f"backtest_{league_lower.replace(' ', '_')}_{args.season.replace('/', '-')}.json"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(run_to_dict(run), f, ensure_ascii=False, indent=2)
    logger.info(f"Saved → {out_path}  ({run.metrics.get('n_success', 0)} successful rows)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
