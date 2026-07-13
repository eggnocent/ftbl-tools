"""
Test final whoscored_http.py — get_team_stats() via intercept.

Run: venv/bin/python -u test_whoscored_http.py
"""

import json
import logging
import sys
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=[logging.StreamHandler(sys.stdout)])

from backend.scraper.whoscored_http import (
    WhoScoredChallengeError,
    close_session,
    get_team_stats,
)

# Premier League 2024/25
_PL_STAGE_ID  = 22076
_PL_REGION_ID = 252
_PL_TOURN_ID  = 2
_PL_SEASON_ID = 9618


def _check(label: str, cond: bool, extra: str = "") -> bool:
    print(f"  [{'OK  ' if cond else 'FAIL'}] {label}" + (f" — {extra}" if extra else ""))
    return cond


def main():
    all_ok = True

    # ── Test 1: get_team_stats() ──────────────────────────────────────────────
    print("\n=== Test 1: get_team_stats() PL 24/25 ===")
    t0 = time.time()
    try:
        result = get_team_stats(
            stage_id=_PL_STAGE_ID,
            region_id=_PL_REGION_ID,
            tournament_id=_PL_TOURN_ID,
            season_id=_PL_SEASON_ID,
        )
        elapsed = time.time() - t0
        print(f"\n  Selesai dalam {elapsed:.1f}s")
        print(f"  Categories ter-capture: {list(result.keys())}")

        for cat, teams in result.items():
            all_ok &= _check(f"{cat}: list teams", isinstance(teams, list), f"len={len(teams)}")
            if teams:
                sample = teams[0]
                all_ok &= _check(f"{cat}: ada teamId", "teamId" in sample)
                all_ok &= _check(f"{cat}: ada teamName", "teamName" in sample)

        # ── Print sample data ──────────────────────────────────────────────────
        if "summaryteam" in result:
            print(f"\n  === Sample summaryteam (top 5 by rating) ===")
            teams = sorted(result["summaryteam"], key=lambda x: x.get("rating", 0), reverse=True)
            for t in teams[:5]:
                print(f"    [{t.get('ranking','-'):2}] {t.get('teamName','?'):25s} "
                      f"rating={t.get('rating','?'):.2f}  "
                      f"apps={t.get('apps','?')}  "
                      f"goals={t.get('goal','?')}  "
                      f"shots/g={t.get('shotsPerGame','?'):.2f}  "
                      f"poss={t.get('possession',0)*100:.1f}%  "
                      f"pass%={t.get('passSuccess',0)*100:.1f}%")

        if "defensiveteam" in result:
            print(f"\n  === Sample defensiveteam (3 tim) ===")
            for t in result["defensiveteam"][:3]:
                d = {k: v for k, v in t.items() if k not in
                     ("tournamentId","regionCode","tournamentRegionCode","seasonId","seasonName",
                      "tournamentRegionId","isOpta","tournamentName","tournamentRegionName","teamRegionName")}
                print(f"    {t.get('teamName','?'):25s} {json.dumps(d, ensure_ascii=False)[:200]}")

    except WhoScoredChallengeError as e:
        all_ok &= _check("get_team_stats()", False, f"CHALLENGE: {e}")
    except Exception as e:
        import traceback
        all_ok &= _check("get_team_stats()", False, str(e))
        traceback.print_exc()

    # ── Test 2: kecepatan second call (sama stage) ─────────────────────────────
    print("\n=== Test 2: Second call (kecepatan — no browser relaunch) ===")
    t0 = time.time()
    try:
        result2 = get_team_stats(stage_id=_PL_STAGE_ID, region_id=_PL_REGION_ID,
                                  tournament_id=_PL_TOURN_ID, season_id=_PL_SEASON_ID)
        elapsed2 = time.time() - t0
        all_ok &= _check("Second call berhasil", bool(result2), f"elapsed={elapsed2:.1f}s")
    except Exception as e:
        _check("Second call", False, str(e))

    close_session()

    print(f"\n{'='*55}")
    print(f"RESULT: {'ALL OK ✓' if all_ok else 'ADA FAILURE'}")


if __name__ == "__main__":
    main()
