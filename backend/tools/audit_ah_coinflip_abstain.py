"""A/B counterfactual for the AH coin-flip abstain arm.

Measures, on a historical Tier A corpus, whether abstaining AH when
|expected_margin| is below a threshold improves the stake-weighted rate
(ah_settlement) and boolean hit-rate of the remaining picks — versus the
production arm that always bets the marginal favorite at a shallow line.

Counterfactual: the pipeline is run once (arm OFF).  The abstain arm is
simulated by dropping matches with |margin| < threshold from the AH denominator
and recomputing the stake-weighted rate.  This mirrors `_AH_COINFLIP_ABSTAIN_MARGIN`
in market_service without a second full pipeline pass.

Python-only (LLM off), no production writes.  Uses production enrichment minus
source arbitration (legacy mode = no production effect).
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import Counter

os.environ.setdefault("PREMATCH_TEMPORAL_GATE_OFF", "1")

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from dotenv import load_dotenv
load_dotenv()
import logging
logging.disable(logging.CRITICAL)

import backend.services.source_arbitration_service as sa
sa.prepare_match_source_arbitration = lambda *a, **k: None  # legacy mode: no effect

from backend.scraper.espn import TIER_A_LEAGUES
from backend.models.database import SessionLocal, Match, TeamStats
from backend.services.prediction_service import PredictionService
from backend.core.ah_settlement import settle_ah


def sample(db, leagues, per_league):
    ids = []
    for lg in leagues:
        rows = (db.query(Match).filter(
            Match.league == lg, Match.status == "finished",
            Match.home_score.isnot(None), Match.away_score.isnot(None),
            Match.match_date.isnot(None)).order_by(Match.match_date.desc()).all())
        step = max(1, len(rows) // per_league)
        got = 0
        for m in rows[::step]:
            h = db.query(TeamStats.id).filter(TeamStats.team_name == m.home_team, TeamStats.league == lg, TeamStats.ws_xg_per_match > 0).first()
            a = db.query(TeamStats.id).filter(TeamStats.team_name == m.away_team, TeamStats.league == lg, TeamStats.ws_xg_per_match > 0).first()
            if h and a:
                ids.append(m.id); got += 1
                if got >= per_league:
                    break
    return ids


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--per-league", type=int, default=10)
    ap.add_argument("--leagues", nargs="*", default=None)
    ap.add_argument("--thresholds", type=str, default="0.10,0.15,0.20,0.25")
    args = ap.parse_args()

    thresholds = [float(x) for x in args.thresholds.split(",")]
    leagues = args.leagues or TIER_A_LEAGUES
    db = SessionLocal()
    svc = PredictionService(db, model="test-model")
    ids = sample(db, leagues, args.per_league)

    rows = []
    for mid in ids:
        m = db.query(Match).filter(Match.id == mid).first()
        try:
            r = svc.predict_by_match_id(mid, backtest=True, persist=False, use_llm_turn1=False)
        except Exception:
            continue
        ah = (r.get("predictions") or {}).get("asian_handicap") or {}
        side = ah.get("side") or ah.get("prediction")
        line = ah.get("line")
        margin = (r.get("poisson_probs") or {}).get("expected_margin")
        if side is None or line is None or margin is None:
            continue
        s = settle_ah(side, float(line), m.home_score, m.away_score)
        if s is None:
            continue
        corr = ((r.get("backtest") or {}).get("markets") or {}).get("asian_handicap", {}).get("correct")
        rows.append({"margin": float(margin), "won": s.won_stake, "risked": s.risked_stake, "corr": corr})

    def stake(rs):
        w = sum(x["won"] for x in rs); k = sum(x["risked"] for x in rs)
        return (w / k, w, k) if k > 0 else (None, 0.0, 0.0)

    def hitrate(rs):
        ev = [x for x in rs if x["corr"] is not None]
        return sum(1 for x in ev if x["corr"]) / len(ev) if ev else None

    print(f"\nAH coin-flip abstain A/B (n={len(rows)} AH picks, python-only)")
    print(f"{'arm':<26s} {'n':>4s} {'stake-wtd':>10s} {'hit-rate':>9s} {'won/risked':>12s}")

    # baseline: all picks (arm OFF)
    r_all, w, k = stake(rows)
    hr_all = hitrate(rows)
    print(f"{'OFF (always bet)':<26s} {len(rows):>4d} {r_all*100:>9.1f}% {hr_all*100:>8.1f}% {w:>5.1f}/{k:>5.1f}")

    for t in thresholds:
        kept = [x for x in rows if abs(x["margin"]) >= t]
        dropped = len(rows) - len(kept)
        r_kept, w2, k2 = stake(kept)
        hr_kept = hitrate(kept)
        r_str = f"{r_kept*100:.1f}%" if r_kept is not None else "-"
        hr_str = f"{hr_kept*100:.1f}%" if hr_kept is not None else "-"
        print(f"ON (abstain |m|<{t:g}): {len(kept):>4d} {r_str:>10s} {hr_str:>9s} {w2:>5.1f}/{k2:>5.1f}  (dropped {dropped})")

    print("\n(abstain arm = stake-weighted rate of remaining picks after dropping |margin|<threshold)")


if __name__ == "__main__":
    main()
